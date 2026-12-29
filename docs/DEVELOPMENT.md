# 干部人事档案智能整档复核台 V2.0 — 开发与运维详细说明

> 本文档面向开发者与运维人员；仓库首页展示请看 [README.md](../README.md)。

> 面向干部人事档案「一人一文件夹」扫描图像的 **纯离线运行** 智能整档与人工复核系统（首次部署联网下载运行组件，部署完成后完全断网可用）。
> 全栈 Windows 本地运行：**零 Node 构建、零外部 CDN、原图绝对只读**，所有目录路径、表结构、接口契约与命令行均基于当前仓库源码核对编写。

---

## 1. 项目定位与运行环境

### 1.1 项目定位

依据 2018 年《干部人事档案工作条例》第十九条及可热更新 YAML 规则，对按「一人一文件夹」组织的扫描档案图像执行：

**空白/废页过滤 → GPU RapidOCR → 匿名乱序四层漏斗聚份与页序重排 → 前置直通 + Qwen3-4B 精判 → 规则自动编号 → Web 可视化复核 → 双轨无损导出（纸质四表 + 分层排序图片 / 电子多页 PDF + 总台账）**

### 1.2 硬件与离线运行要求

| 项目 | 最低 / 实测基线 | 生产推荐配置 |
|---|---|---|
| 操作系统 | Windows 10 / 11 x64 | Windows 10 / 11 x64 |
| GPU / 显存 | NVIDIA RTX 4060 8 GB（CUDA 12） | RTX 4060 Ti / 5060 Ti / 4070 Ti Super **16 GB** |
| 磁盘空间 | 首次部署联网下载运行时约 8 GB（含便携 Python、依赖、llama.cpp 与 4 类模型，部署后落盘于 `runtime/`）+ 业务工作区按需预留 | NVMe SSD，预留业务图库同盘或 ≥50 GB 空间 |
| 联网要求 | 首次部署需要联网（全部使用国内免代理镜像）；部署完成后**纯断网离线运行**（Web 无任何外部 HTTP/HTTPS CDN、字体或图标依赖） | 内网隔离工作站 |

> 开发者本地准备（`tools\setup_env.ps1` + `tools\download_models.py`）与客户首次部署（`1_一键部署与环境体检.exe`）阶段需要联网；完成运行资产准备后即可完全断网运行。

### 1.3 三条运行红线（严禁违反）

1. **离线资产统一目录（零重复下载）**：程序通过 `.env.v2.ps1` 与 `app/core/paths.py` 默认复用软件根目录下的 `runtime/`——其中包含便携 Python 3.12、`.venv`（`onnxruntime-gpu`、`rapidocr`、`tokenizers`、`fastapi`、`uvicorn`、`img2pdf`；**无 PyTorch、无 CPU 版 `onnxruntime`**）、`bin\llama-cpp\llama-server.exe` 以及锁定权重 `models\`。在开源仓库中该目录位于仓库根下，为**本地目录、被 `.gitignore` 忽略、不入库**；在最小可用交付包中，该目录由 `1_一键部署与环境体检.exe` 首次部署时在安装目录自动创建，结构与开源仓库本地 `runtime/` 完全一致。
2. **缓存隔离铁律**：`.env.v2.ps1` 强制将 `UV_PYTHON_INSTALL_DIR`、`UV_CACHE_DIR`、`UV_TOOL_DIR`、`UV_TOOL_BIN_DIR`、`PIP_CACHE_DIR`、`HF_HOME`、`HUGGINGFACE_HUB_CACHE`、`MODELSCOPE_CACHE`、`XDG_CACHE_HOME`、`RAPIDOCR_HOME`、`TEMP`、`TMP`（及 `TORCH_HOME`）全部重定向至仓库本地的 `.cache\` 与 `runtime\.python\`，不污染系统盘用户目录。部署向导同样将 uv 缓存、下载缓存与临时目录重定向至安装目录的 `runtime\.cache\` 与 `.cache\`。
3. **原始档案绝对只读铁律**：系统绝不原地重命名、旋转、移动、覆盖或删除 `input_root` 中的任何原图；页面旋转角仅写入 `state.db` 并在预览/导出时按需转正；「转给另一人」仅做逻辑归属划转；「删除批次」仅删 `workspaces/<batch_id>/` 工作区目录；导出 API 显式禁止 `output_root` 位于 `input_root` 内部。

---

## 2. 目录结构

仓库为**单根目录**布局，下列标注「本地目录，不入库」的路径均被 `.gitignore` 忽略，不包含在 Git 仓库中：

```text
<仓库根>/                          # GitHub 开源仓库根目录
├── 开始整理V2.bat                  # 启动入口（调用 scripts\launch_web.ps1，支持便携路径自愈；开源与交付包通用）
├── 一键打包.bat                    # 开发者一键打包入口（调用 scripts\oneclick_pack.ps1，生成最小可用交付包 ZIP；仅存在于开源仓库）
├── .env.v2.ps1                     # 环境变量注入脚本（12+ 项缓存重定向，复用根目录 runtime/；开源与交付包通用）
├── .gitignore                      # 忽略本地运行资产、运行产物、构建缓存与打包成品
├── LICENSE                         # Apache-2.0 许可证全文（仅开源仓库，不进入最小交付包）
├── README.md                       # 仓库首页展示（开源仓库与最小交付包均附带）
├── docs/
│   └── DEVELOPMENT.md              # 本文：开发与运维详细说明（仅开源仓库）
├── requirements.txt                # 精简后的锁定版本 Python 依赖清单（仅开源仓库；打包部署 EXE 时内嵌）
├── config/
│   ├── settings.yaml               # 固化最优运行参数（OCR/Embedding/Reranker/LLM/VLM/服务）
│   ├── rules_default_2018.yaml     # 十大类国标热更新规则（子目、编号模板、多日期、剔除词、隔页策略）
│   └── classification.schema.json  # Qwen3-4B JSON Schema（已修 [0-9] 正则与 maxItems=12）
├── app/
│   ├── core/
│   │   ├── paths.py                # 路径解析、离线资产探测、sanitize_batch_dir_name 批次目录清洗
│   │   ├── db.py                   # 双库 SQLite WAL 仓库层（BatchStore、创建/复用/安全删批次、JSONL 进度日志锁）
│   │   ├── ocr.py                  # GPU RapidOCR 封装（cuDNN DLL 注册、HEURISTIC、Arena 限额、解码预取）
│   │   ├── layout.py               # 空白/红章/OSD、多行标题与年度副标题合并、normalize_standard_title 规范化
│   │   ├── reorder.py              # 匿名防作弊四层漏斗（L1–L4）聚份/页序重排与异人串页检测
│   │   ├── rules_engine.py         # RulesEngineV2（剔除二次复核、类目隔页识别、子目防跨类清洗、编号排位）
│   │   ├── llm_client.py           # Qwen3-4B llama-server 生命周期管理、首尾拼接 Prompt 与 Schema 客户端
│   │   ├── vlm_plugin.py           # 阶段 4 VLM 视觉兜底抽象接口与队列打标（占位实现）
│   │   ├── worker_runner.py        # OS 子进程 GPU 显存硬隔离工作器（--stage ocr|embed|rerank|llm）
│   │   └── pipeline.py             # 批次流水线调度控制器（导入、启停/断点续传、总权重进度、规则热重算）
│   ├── api/
│   │   ├── server.py               # FastAPI 应用入口、异常处理器、路由注册与零 CDN 静态托管
│   │   ├── routes_batches.py       # 批次 CRUD（含 reuse_if_exists / DELETE）、启停续传、SSE 遥测与增量日志
│   │   ├── routes_review.py        # 人员队列、单人工作区、原图/缩略图旋转流、拆合份/拖拽/划转/锁定/剔除恢复
│   │   ├── routes_clusters.py      # 相似异常簇余弦聚合与一键批确认（跳过 manual_lock）
│   │   ├── routes_rules.py         # 规则读取/校验/保存快照/历史回滚/触发热重算
│   │   └── routes_export.py        # 双轨导出 API（自选 output_root）+ 本机目录工具（pick-dir / open-dir）
│   └── export/
│       ├── paper_exporter.py       # 轨道 A：UTF-8 BOM 四表 CSV + 按大类/子目分层硬链接/转正排序图片
│       └── pdf_exporter.py         # 轨道 B：img2pdf 无损多页 PDF（按人/十大类/[子目]）+ archive_manifest.csv
├── web/                            # 原生 HTML5 + CSS3 + ES Modules（零 Node / 零 CDN）
│   ├── index.html                  # 4 大主视图 + 编辑/双轨导出/转给另一人 3 个弹窗
│   ├── styles.css                  # 深林绿政务主题、三级折叠树防挤压、规则网格防穿模、导出卡片样式
│   └── js/
│       ├── api.js                  # 统一 apiFetch、toast、escapeHtml、pageImageUrl 与十大类常量
│       ├── app.js                  # ArchiveApp 总控、导航切换、全局批次选择器与快捷键
│       ├── batches.js              # 批次创建/防重名复用/删除、SSE 进度与日志去重、SVG GPU 曲线
│       ├── review.js               # 三栏复核台（画布缩放拖拽、三级可折叠份页树、多选/拖拽/划转/剔除池）
│       ├── clusters.js             # 相似异常簇卡片视图与一键批量归类/剔除
│       ├── rules.js                # 可视化规则热配置、1–10 类二级子目手风琴编辑器、YAML 双向同步
│       └── export.js               # 双轨导出弹窗（记住上次路径、浏览选择、中文统计卡片、一键打开文件夹）
├── scripts/
│   ├── relocate_runtime.ps1        # 便携 Python 路径自愈（自动替换 uv 硬编码启动器 + 重写 pyvenv.cfg 为真实路径）
│   ├── launch_web.ps1              # 先调用 relocate_runtime.ps1 自愈，再顺延端口/TCP 探活拉起浏览器并启动 uvicorn
│   ├── deploy_client.ps1           # 开发者命令行部署与环境体检（保留在开源仓库，不进入最小交付包）
│   ├── build_deploy_exe.ps1        # 用 uv + PyInstaller 构建部署向导 EXE（中间产物在 .cache\build\，不入库）
│   ├── oneclick_pack.ps1           # 开发者一键打包交互入口（弹窗选目录、目标盘空间检查 >=1 GB 并调用 package_offline.ps1）
│   ├── package_offline.ps1         # 构建最小可用交付包（不含 runtime/；调用 build_deploy_exe.ps1 生成部署 EXE，自动生成 ZIP）
│   └── zip_bundle.py               # Python 3.12 高速 ZIP64 打包引擎（智能分类型压缩 + SHA-256 校验报告）
├── tools/
│   ├── setup_env.ps1               # 开发者本地环境初始化（uv 安装便携 Python 3.12 → 创建 runtime\.venv → 按 requirements.txt 安装依赖）
│   ├── download_models.py          # 命令行下载/校验模型与 llama.cpp（读取 model_sources.json，支持 --only / --verify-only / --runtime-root）
│   ├── model_sources.json          # 锁定下载清单：模型 15 个文件 + llama.cpp 构建包（国内镜像优先的 URL 回退列表 / 大小 / SHA256 / 目标路径）
│   └── deploy_wizard/              # 部署向导 EXE 源码（tkinter GUI + 标准库下载器，PyInstaller 打包）
│       ├── __init__.py
│       ├── app.py                  # GUI 入口（4 阶段清单、进度条、日志、开始部署/重新检测/打开目录/启动软件；支持 --check-only / --version）
│       ├── core.py                 # 部署流程、环境自检、最终校验、桌面快捷方式、deploy.log（可 CLI 调用）
│       └── downloader.py           # 标准库流式下载/断点续传/SHA256 校验/多 URL 回退（GUI 与 CLI 共用）
├── tests/
│   └── test_core_cpu.py            # 核心模块纯 CPU 单元测试（db/upsert_page、layout、子目清洗、批次命名与删除、分层图片导出等）
├── tests_ui/
│   └── test_api_smoke.py           # py_compile、零 CDN、node --check、DOM ID 匹配与全路由 HTTP 冒烟联调
│
├── runtime/                        # 【本地目录，不入库】运行资产：便携 Python 3.12、.venv、bin\llama-cpp、锁定 models、deploy.log
├── workspaces/                     # 【本地目录，不入库】按批次名命名的独立工作区（workspaces/<batch_id>/，运行时生成）
├── exports/                        # 【本地目录，不入库】默认双轨导出根目录（exports/<安全批次名>/，运行时生成）
├── data/                           # 【本地目录，不入库】运行期隔离数据目录（运行时生成）
├── logs/                           # 【本地目录，不入库】系统级运行日志目录（运行时生成）
├── .cache/                         # 【本地目录，不入库】仓库本地隔离缓存（uv/pip/hf/modelscope/rapidocr/tmp/torch、部署 EXE 构建中间产物 build_venv/build）
└── dist/                           # 【本地目录，不入库】最小交付包默认输出目录（ZIP 与 SHA-256 校验报告）
```

> 说明：
> - `config/rules_history/` 为规则热保存与回滚前自动生成的历史 YAML 快照目录，同样被 `.gitignore` 忽略。
> - `使用说明.txt`、`1_一键部署与环境体检.exe` 不在开源仓库根目录中，由 `scripts\package_offline.ps1` 在打包时生成并放入最小交付包。
> - `runtime/` 仅存在于本地开发机与客户部署后的安装目录中，**不进入 GitHub 仓库，也不进入最小交付包**。

---

## 3. 分发模式：开源仓库与最小可用交付包

本项目同时维护两套产物，职责严格区分：

| 维度 | 开源仓库（GitHub） | 最小可用交付包（`一键打包.bat` 生成） |
|---|---|---|
| 面向对象 | 开发者 / 二次开发者 / 开源用户 | 非程序员客户、内网业务人员 |
| 内容 | 全部源码（`app/`、`web/`、`config/`）、运维与部署脚本（`scripts/`）、环境与下载工具（`tools/`）、打包脚本、测试（`tests/`、`tests_ui/`）与文档 | 仅部署与启动所需文件（见 3.2） |
| 运行资产 | 不随仓库分发；本地放在仓库根 `runtime/`（gitignore，不入库），由开发者用 `tools\setup_env.ps1` + `tools\download_models.py` 准备 | 不包含 `runtime/`；由 `1_一键部署与环境体检.exe` 在首次部署时从国内免代理镜像联网下载（整体约 8 GB）到安装目录 `runtime/` |
| 获取方式 | `git clone` 开源仓库 | 开发者运行 `一键打包.bat` 产出 `干部人事档案智能整档V2.0_部署包_<日期>.zip` |

### 3.1 开源仓库（GitHub）

- 包含全部业务源码、全部运维/部署脚本（`scripts/deploy_client.ps1`、`scripts/build_deploy_exe.ps1`、`scripts/oneclick_pack.ps1`、`scripts/package_offline.ps1`、`scripts/zip_bundle.py` 等）、环境工具（`tools/setup_env.ps1`、`tools/download_models.py`、`tools/model_sources.json`、`tools/deploy_wizard/`）、测试与文档。
- 本地运行资产位于仓库根的 `runtime/`（已被 `.gitignore` 忽略，不入库）；开发者按第 6 章用 `tools\setup_env.ps1` + `tools\download_models.py`（或直接运行 `tools\deploy_wizard\app.py` 部署向导）准备。
- 遵守第三方许可证，仓库**不包含**任何模型权重、`llama-server.exe`、CUDA/cuDNN DLL、便携 Python、`.venv`、构建中间产物与 ZIP 成品。

### 3.2 最小可用交付包

`scripts\package_offline.ps1` 输出的交付包结构（ZIP 根目录为 `干部人事档案智能整档V2.0/`）：

```text
干部人事档案智能整档V2.0/
├── 1_一键部署与环境体检.exe        # GUI 部署向导（自检 + 联网下载运行时 + 安装校验 + 桌面快捷方式）
├── 开始整理V2.bat                 # 启动入口（调用 scripts\launch_web.ps1）
├── 使用说明.txt                   # 面向非程序员的中文操作说明
├── README.md                      # 仓库首页展示（随包保留）
├── .env.v2.ps1                    # 便携环境脚本（RuntimeRoot = <安装目录>\runtime）
├── app/                           # 业务源码
├── web/                           # 前端静态资源
├── config/                        # 仅 settings.yaml、classification.schema.json、rules_default_2018.yaml
└── scripts/
    ├── launch_web.ps1
    └── relocate_runtime.ps1
```

- 打包时还会在交付包根目录额外生成 `offline_bundle_manifest.json`（最小包清单：产物类型 `minimal_deploy_bundle`、组件与排除项、部署 EXE 文件名、`runtime_included: false` 等）。
- **不包含**：`runtime/`、`tools/`、`tests/`、`tests_ui/`、旧的部署体检脚本 `scripts/deploy_client.ps1`、打包脚本（`scripts/build_deploy_exe.ps1`、`scripts/oneclick_pack.ps1`、`scripts/package_offline.ps1`、`scripts/zip_bundle.py`）、`一键打包.bat`、`requirements.txt`、`LICENSE`。
- 成品 ZIP 命名：`干部人事档案智能整档V2.0_部署包_<日期YYYYMMDD>.zip`，同目录生成 `干部人事档案智能整档V2.0_部署包_<日期YYYYMMDD>.manifest.json` 校验报告；默认输出到仓库根 `dist\`。

---

## 4. 模型、推理引擎与下载清单

为遵守第三方许可证并保持仓库轻量，**本仓库不包含任何模型权重、`llama-server.exe` 等推理二进制、CUDA/cuDNN DLL、便携 Python 与 `.venv` 虚拟环境**。这些内容全部位于本地目录 `runtime/`（已被 `.gitignore` 忽略），需由使用者按下方机制准备。

### 4.1 四类锁定模型与上游来源

| 模块 | 本地相对路径（`runtime/` 下） | 模型 | 上游仓库 / 来源 | 许可证归属 |
|---|---|---|---|---|
| GPU OCR | `models/ocr/PP-OCRv5/{det,rec,cls}/` | PP-OCRv5 mobile det / rec / cls（含识别字典） | RapidAI / RapidOCR（下载清单 `tools/model_sources.json` 中固定为 ModelScope 魔搭镜像直链，回退 hf-mirror.com） | 遵循 RapidOCR / RapidAI 及上游模型仓库声明，以其许可证为准 |
| Embedding | `models/embedding/bge-small-zh-v1.5/onnx/model.onnx`（及 config/tokenizer 等 6 个文件） | bge-small-zh-v1.5（ONNX） | BAAI / Xenova（`Xenova/bge-small-zh-v1.5`） | 遵循 BAAI / Xenova 上游模型仓库声明 |
| Reranker | `models/reranker/bge-reranker-v2-m3-ONNX/onnx/model_fp16.onnx`（及 config/tokenizer 等 5 个文件） | bge-reranker-v2-m3（ONNX fp16） | BAAI / onnx-community（`onnx-community/bge-reranker-v2-m3-ONNX`） | 遵循 BAAI / onnx-community 上游模型仓库声明 |
| 主精判 LLM | `models/llm/Qwen3-4B-Instruct-2507-Q4_K_M.gguf` | Qwen3-4B-Instruct-2507（GGUF Q4_K_M） | Qwen / unsloth（`unsloth/Qwen3-4B-Instruct-2507-GGUF`） | 遵循 Qwen / unsloth 上游模型仓库声明 |

> 上述模型均不随本仓库与最小交付包分发，由部署向导（`tools/deploy_wizard/`）或 `tools/download_models.py` 按 `tools/model_sources.json` 在运行时直接下载到 `runtime/models/`（4 类共 15 个文件，合计约 3.8 GB）。**各模型的具体许可条款与使用限制以对应上游模型仓库的声明为准**，使用前请自行核对上游许可证。

### 4.2 推理引擎与运行时

- **`llama.cpp` Windows CUDA 构建**：固定使用 `b13604` 版本的 Windows CUDA 12.4 x64 预编译包 `llama-b13604-bin-win-cuda-12.4-x64.zip`（约 389 MB）。部署向导与 `tools\download_models.py` 会自动下载、校验 SHA256 并解压到 `runtime\bin\llama-cpp\`，解压时仅保留 `llama-server.exe`、全部 `.dll` 以及 `LICENSE*` / `README*` 文件，跳过 `llama-cli.exe`、`llama-bench.exe`、`llama-connect.exe` 等无关工具 exe；压缩包缓存在 `runtime\.cache\downloads\`。
- **便携 Python 与虚拟环境**：
  - 开源仓库开发机：通过 `tools\setup_env.ps1` 在 `runtime\.python\` 与 `runtime\.venv\` 中自动重建，无需手工安装。
  - 最小交付包客户机：由 `1_一键部署与环境体检.exe` 使用内嵌的 `uv.exe` 自动完成（不要求客户机预装 uv 或 Python），依次创建 `runtime\.python\`（便携 Python 3.12）、`runtime\.venv\` 并按内嵌的 `requirements.txt` 安装依赖，安装后检查并卸载可能混入的 CPU 版 `onnxruntime`，重装 `onnxruntime-gpu==1.26.0`。

### 4.3 下载清单与国内免代理镜像

统一下载清单为 `tools/model_sources.json`（打包部署 EXE 时会内嵌进 EXE），每个条目包含 `target`（相对 `runtime/` 的目标路径）、`urls`（按优先级排列的回退列表）、`size`、`sha256`：

| 清单分组 | 条目数 | 主下载源（国内免代理） | 回退源 |
|---|---|---|---|
| OCR (`ocr`) | 3 | ModelScope（魔搭）直链 `https://www.modelscope.cn/models/RapidAI/RapidOCR/...` | 同仓库 master 版本直链 → `hf-mirror.com` |
| Embedding (`embedding`) | 6 | ModelScope 直链 `https://www.modelscope.cn/models/Xenova/bge-small-zh-v1.5/...` | `https://hf-mirror.com/Xenova/bge-small-zh-v1.5/...` |
| Reranker (`reranker`) | 5 | ModelScope 直链 `https://www.modelscope.cn/models/onnx-community/bge-reranker-v2-m3-ONNX/...` | `https://hf-mirror.com/onnx-community/bge-reranker-v2-m3-ONNX/...` |
| 主精判 LLM (`llm`) | 1 | ModelScope 直链 `https://www.modelscope.cn/models/unsloth/Qwen3-4B-Instruct-2507-GGUF/...` | `https://hf-mirror.com/unsloth/Qwen3-4B-Instruct-2507-GGUF/...` |
| llama.cpp (`llama_cpp`) | 1 个 ZIP | `https://gh-proxy.com/https://github.com/ggml-org/llama.cpp/releases/download/b13604/llama-b13604-bin-win-cuda-12.4-x64.zip` | GitHub 直连 `https://github.com/ggml-org/llama.cpp/releases/download/b13604/llama-b13604-bin-win-cuda-12.4-x64.zip` |

- 环境变量 `DEPLOY_LLAMA_URL` 可覆盖 llama.cpp 下载地址（优先级高于清单中的 `urls`，便于内网镜像或离线调试）。
- 默认链路全部走国内免代理镜像；国内镜像全部失败时才回退国外直连，并在日志中给出明确提示。
- 便携 Python 3.12 下载使用 `gh-proxy.com` 镜像的 python-build-standalone（`UV_PYTHON_INSTALL_MIRROR`，并加 `--no-bin` 不写入用户目录）；Python 依赖安装默认使用清华 PyPI 镜像（`UV_DEFAULT_INDEX` / `PIP_INDEX_URL`）。
- 下载器实现位于 `tools/deploy_wizard/downloader.py`（GUI 部署向导与 `tools/download_models.py` 共用）：**纯 Python 标准库**（`urllib.request`）流式下载（1 MB 分块）+ 进度回调、`.part` 断点续传（HTTP Range，服务器不支持则重下）、已有且大小 / SHA256 匹配的文件直接跳过、下载完成强制校验 SHA256、单个 URL 失败自动切换下一个、全部失败抛出中文错误。**不再依赖 `modelscope` / `huggingface_hub` SDK**。

---

## 5. 最小可用交付包与部署向导

### 5.1 部署向导界面（`1_一键部署与环境体检.exe`）

`1_一键部署与环境体检.exe` 由 `tools/deploy_wizard/app.py` 经 PyInstaller 打包生成（单文件、无控制台窗口、内嵌 `uv.exe`、`model_sources.json` 与 `requirements.txt`），启动后自动执行一次环境体检：

- 窗口标题「干部人事档案智能整档 V2.0 — 一键部署与环境体检」，基于 tkinter/ttk，中文界面（Microsoft YaHei UI），820×560 基准尺寸并适配高 DPI、自动居中。
- 顶部产品标题与说明；中部 **4 阶段状态清单**（① 环境自检 ② 下载推理引擎与模型 ③ 安装运行环境 ④ 部署校验与收尾）+ 总进度条 + 当前任务文本 + 可滚动日志区；底部按钮：「开始部署」「暂停部署 / 继续部署」「终止部署」「重新检测」「打开安装目录」「启动软件」（部署完成且 `runtime\.venv\Scripts\python.exe` 与 `开始整理V2.bat` 均存在时启用）。
- 部署过程中可点击「暂停部署」暂停下载与挂起 `uv` 子进程，按钮变为「继续部署」；点击「终止部署」会立即结束后台进程树（含 `uv.exe`）、清理临时下载文件并恢复可重新部署状态；直接关闭窗口同样会终止部署并清理，不会在后台残留下载进程。

### 5.2 部署流程（`tools/deploy_wizard/core.py`，全部步骤幂等）

1. **环境自检（① 阶段）**：
   - 操作系统：必须是 64 位 Windows 10/11（不满足阻断）；
   - NVIDIA GPU：通过 `nvidia-smi` 读取显卡型号、显存与驱动版本（未检测到 `nvidia-smi` 或执行失败阻断；显存 < 7500 MiB 仅警告）；
   - 磁盘空间：安装目录所在磁盘剩余 < 10 GB 阻断，< 15 GB 警告（建议预留 ≥15 GB）；
   - 网络连通性：对下载源（`https://www.modelscope.cn`）探测，失败仅警告不阻断，可稍后重试；
   - 定位 `uv`：EXE 模式使用内嵌 `uv.exe`，源码模式使用 PATH 或 `%USERPROFILE%\.local\bin\uv.exe`。
2. **下载推理引擎与模型（② 阶段）**：按 `model_sources.json` 从国内镜像下载 `llama-b13604-bin-win-cuda-12.4-x64.zip` 到 `runtime\.cache\downloads`，校验 SHA256 后解压到 `runtime\bin\llama-cpp`；随后逐个下载 4 类模型共 15 个文件到 `runtime\models\...`，实时显示单文件进度与校验状态。
3. **安装运行环境（③ 阶段）**：`uv python install 3.12` 到 `runtime\.python`；`uv venv --python 3.12 --managed-python --seed runtime\.venv`；用内嵌 `requirements.txt` 执行 `uv pip install`；若混入 CPU 版 `onnxruntime` 则卸载并重装 `onnxruntime-gpu==1.26.0`；最后把真实 CPython 目录的 `python.exe`、`pythonw.exe`、`python3.dll`、`python312.dll`、`vcruntime140.dll`、`vcruntime140_1.dll` 固化到 `runtime\.venv\Scripts` 并重写 `pyvenv.cfg`，实现目录可移动。
4. **部署校验与收尾（④ 阶段）**：用 `runtime\.venv\Scripts\python.exe` 导入校验核心依赖（`fastapi`、`uvicorn`、`onnxruntime`、`rapidocr`、`img2pdf`、`yaml`、`tokenizers`，`httpx` 为可选警告项），确认 `CUDAExecutionProvider` 可用、`llama-server.exe` 与全部模型存在且大小 / SHA256 正确；创建桌面快捷方式「干部人事档案智能整档 V2.0」（指向安装目录下的 `开始整理V2.bat`）；将完整部署日志写入 `runtime\deploy.log`。
5. **完成后使用**：点击向导中的「启动软件」，或直接双击安装目录下的 `开始整理V2.bat`，浏览器自动打开操作界面（`http://127.0.0.1:8787`，端口占用自动顺延）。

### 5.3 中断续传、重跑与日志

- 部署过程中断（断网、磁盘不足等非主动终止情况）后，重新双击 `1_一键部署与环境体检.exe` 并点击「开始部署」即可：`.part` 文件自动续传，已存在且大小 / SHA256 校验通过的文件与步骤自动跳过，无需从零重复下载。
- **暂停 / 继续**：点击「暂停部署」后停止读取下载数据并挂起 `uv` 子进程，保留 `.part` 以便继续；点击「继续部署」从断点恢复。
- **终止 / 关闭窗口**：点击「终止部署」或确认关闭窗口时，立即结束 `uv.exe` 等子进程树，停止下载，并自动清理临时下载文件（`runtime\.cache` 中的 llama.cpp 压缩包、临时依赖清单、所有残留 `*.part` 与临时解压目录）；部署完成后同样会自动执行该清理。EXE 模式下还会清理安装目录 `.cache` 缓存（源码模式仅清理 `.cache\tmp` 与 `.cache\pip`，保留构建产物）。
- 移动整个交付包文件夹或换机后，重新运行部署向导可自动修正路径并校验已下载组件；也可直接双击 `开始整理V2.bat`，由 `scripts\relocate_runtime.ps1` 在 1 秒内自愈便携 Python 路径。
- 部署日志位于 `runtime\deploy.log`，向导内日志区同步实时展示；排查问题时请连同日志一并反馈。
- 首次部署需联网（整体约 8 GB：llama.cpp 构建包约 389 MB、4 类模型约 3.8 GB、便携 Python 3.12 与 venv 依赖），部署完成后即可完全离线运行。

### 5.4 命令行自检模式（`--check-only`）

部署向导同时提供无窗口命令行自检，供自动化验证与排障（不下载、不修改系统）：

```powershell
# 源码模式（在仓库根目录执行；检查系统/显卡/磁盘/网络 + 下载清单 + requirements.txt + uv）
runtime\.venv\Scripts\python.exe tools\deploy_wizard\app.py --check-only

# 构建后的部署 EXE 模式（在交付包根目录执行；窗口程序会自动附着父控制台输出）
.\1_一键部署与环境体检.exe --check-only

# 查看向导版本号
.\1_一键部署与环境体检.exe --version
```

`--check-only` 会输出中文体检明细与一行 `RESULT_JSON={...}` 摘要；无阻断项退出码为 `0`，存在阻断项退出码为 `1`。

---

## 6. 开源用户快速开始 / 本地开发

> 环境前提：Windows 10 / 11 x64，已安装 NVIDIA 显卡驱动（支持 CUDA 12），并已安装 [uv](https://docs.astral.sh/uv/)（例如 `winget install --id=astral-sh.uv`）。首次准备需要联网（全部走国内免代理镜像），之后可完全断网运行。

1. **安装 `uv`**（若尚未安装）：
   ```powershell
   winget install --id=astral-sh.uv
   ```
   或参考 uv 官方文档安装后确认 `uv --version` 可用。

2. **在仓库根目录初始化本地运行环境**：
   ```powershell
   pwsh -NoProfile -File tools\setup_env.ps1
   ```
   该脚本会在仓库根 `runtime\` 下创建运行目录，并把全部缓存/临时目录重定向到仓库根 `.cache\`，安装便携 Python 3.12 到 `runtime\.python\`，创建 `runtime\.venv\`，按精简后的 `requirements.txt` 安装锁定依赖，卸载可能被连带拉入的 CPU 版 `onnxruntime`，最后执行导入自检。如需指定其他运行资产位置，可使用 `-P0Root "<目标目录>"`（此时需同步设置 `ARCHIVE_P0_ROOT` 环境变量）。
   > 说明：`tools\setup_env.ps1` 是**开发者环境初始化工具**；客户使用最小交付包内的 `1_一键部署与环境体检.exe` 完成等效部署，无需执行本脚本。

3. **下载并校验推理引擎与锁定模型**（读取 `tools/model_sources.json`）：
   ```powershell
   # 下载全部：llama.cpp 构建包（解压到 runtime\bin\llama-cpp）+ 4 类模型（下载到 runtime\models）
   runtime\.venv\Scripts\python.exe tools\download_models.py

   # 仅下载指定分组（可多选：ocr embedding reranker llm llama，或 all）
   runtime\.venv\Scripts\python.exe tools\download_models.py --only llama
   runtime\.venv\Scripts\python.exe tools\download_models.py --only ocr embedding

   # 仅校验本地已有文件的大小与 SHA256，不触发下载
   runtime\.venv\Scripts\python.exe tools\download_models.py --verify-only

   # 指定其他运行时根目录（默认 <仓库根>\runtime）
   runtime\.venv\Scripts\python.exe tools\download_models.py --runtime-root "D:\MyAssets\runtime"
   ```
   下载器为纯标准库实现：模型优先 ModelScope（魔搭）国内直链、回退 hf-mirror.com；llama.cpp 压缩包优先 `gh-proxy.com` 镜像、回退 GitHub 直连（可用环境变量 `DEPLOY_LLAMA_URL` 覆盖）；便携 Python 与 PyPI 依赖同样默认走国内镜像（`gh-proxy.com` 的 python-build-standalone、清华 PyPI）；支持 `.part` 断点续传与已校验文件跳过，下载后强制校验 SHA256，不再依赖 `modelscope` / `huggingface_hub` SDK。llama.cpp 解压仅保留 `llama-server.exe`、全部 `.dll` 与 `LICENSE*`/`README*` 文件。

4. **环境与部署资源自检**（可选，建议首次运行与排障时执行）：
   ```powershell
   runtime\.venv\Scripts\python.exe tools\deploy_wizard\app.py --check-only
   ```
   也可直接以源码方式运行 GUI 部署向导（等效于交付包的 `1_一键部署与环境体检.exe`）：
   ```powershell
   runtime\.venv\Scripts\python.exe tools\deploy_wizard\app.py
   ```

5. **启动服务**：双击仓库根目录的 `开始整理V2.bat`（或命令行执行 `.\开始整理V2.bat`）。脚本会自愈便携运行时路径、在默认端口 `127.0.0.1:8787` 被占用时自动顺延端口并打开浏览器。保持黑色控制台窗口开启；关闭窗口即停止服务。

   > 命令行等价启动方式（不自动打开浏览器）：
   > ```powershell
   > . .\.env.v2.ps1
   > pwsh -NoProfile -File scripts\launch_web.ps1 -Port 8787 -NoBrowser
   > ```

### 6.1 依赖说明（`requirements.txt`）

- 运行时依赖已精简：**已移除 `scikit-learn`、`psutil`、`modelscope`、`huggingface_hub`**（以及仅为其服务的间接包），保留 Web（`fastapi`、`uvicorn`、`python-multipart`、`pydantic`）、GPU 推理（`onnxruntime-gpu` 与 NVIDIA CUDA/cuDNN 轮子）、OCR/图像（`rapidocr`、`opencv-python-headless`、`pillow`、`numpy`、`pyclipper`、`shapely`）、向量/重排（`tokenizers`）、PDF（`img2pdf`、`pikepdf`）、配置与工具（`PyYAML`、`jsonschema`、`httpx`、`tqdm`）。
- 模型与引擎下载逻辑统一位于 `tools/deploy_wizard/downloader.py`（GUI 向导与 `core.py` 复用）与 `tools/download_models.py`（命令行封装），两者仅使用 Python 标准库，无需额外 SDK。
- `pyinstaller` 仅在开发机构建部署 EXE 时临时安装到 `.cache\build_venv`，**不进入** `requirements.txt` 与运行时环境。

---

## 7. 构建与打包

打包链路：`一键打包.bat` → `scripts\oneclick_pack.ps1` → `scripts\package_offline.ps1` →（内部调用）`scripts\build_deploy_exe.ps1`。

### 7.1 构建部署向导 EXE（`scripts\build_deploy_exe.ps1`）

```powershell
# 默认构建到 <仓库根>\.cache\build\一键部署与环境体检.exe（源文件未变更时自动跳过）
pwsh -NoProfile -File scripts\build_deploy_exe.ps1

# 指定输出路径并强制重建（清理并重建构建虚拟环境与 PyInstaller 产物）
pwsh -NoProfile -File scripts\build_deploy_exe.ps1 -OutputPath "D:\out\1_一键部署与环境体检.exe" -Force
```

- 使用 `uv` 创建隔离的构建虚拟环境 `.cache\build_venv` 并安装 PyInstaller，调用 `PyInstaller --onefile --windowed --name deploy_wizard --add-binary uv.exe --add-data model_sources.json --add-data requirements.txt --paths tools\deploy_wizard tools\deploy_wizard\app.py` 生成单文件无控制台 EXE（约 60–90 MB，含内嵌 `uv.exe`）。
- 所有构建中间产物（构建 venv、PyInstaller 输出、日志 `.cache\build\pyinstaller.log`）均位于 `.cache\` 下（已 `.gitignore`），不进入仓库。
- 构建需要本机具备 `uv`（PATH 或 `%USERPROFILE%\.local\bin\uv.exe`）并能联网安装 PyInstaller。

### 7.2 打最小可用交付包

```powershell
# 交互式一键打包：弹窗选择 ZIP 保存目录（取消即退出），检查目标盘剩余空间 >= 1 GB 后调用 package_offline.ps1
.\一键打包.bat
# 或直接运行交互脚本
pwsh -NoProfile -File scripts\oneclick_pack.ps1

# 命令行 DryRun：仅做组件统计与必需文件校验，不构建 EXE、不复制、不写 ZIP
pwsh -NoProfile -File scripts\package_offline.ps1 -DryRun

# 正式打包：暂存目录在 -OutputDir（默认 dist\），ZIP 输出到 -ZipOutputDir（默认 dist\），打包后自动清理暂存目录
pwsh -NoProfile -File scripts\package_offline.ps1 -OutputDir "D:\out" -ZipOutputDir "D:\Release"

# 仅构建暂存目录（不生成 ZIP、不清理暂存目录），便于检查交付包内容
pwsh -NoProfile -File scripts\package_offline.ps1 -OutputDir "D:\out" -KeepStaging
```

- 参数：`-DryRun`、`-OutputDir`（默认 `dist`）、`-ZipOutputDir`（默认 `dist`）、`-TopFolderName`（默认 `干部人事档案智能整档V2.0`）、`-KeepStaging`。
- 流程：复制最小包组件（`app`、`web`、`config` 三件套、`scripts\launch_web.ps1`、`scripts\relocate_runtime.ps1`、`.env.v2.ps1`、`README.md`）→ 调用 `scripts\build_deploy_exe.ps1` 生成 `.cache\build\一键部署与环境体检.exe` 并复制为暂存根目录 `1_一键部署与环境体检.exe` → 生成 `开始整理V2.bat`、`使用说明.txt`、`offline_bundle_manifest.json` → 调用 `scripts\zip_bundle.py` 生成 `干部人事档案智能整档V2.0_部署包_<日期YYYYMMDD>.zip` 与同名 `.manifest.json` 校验报告（ZIP 引擎默认使用 `runtime\.venv\Scripts\python.exe`，也可通过环境变量 `ARCHIVE_V2_PYTHON` 指定，未准备 venv 时回退系统 `python.exe` / `py.exe`）。
- 最小包**绝不包含** `runtime/`、`tools/`、`tests/`、`tests_ui/`、`deploy_client.ps1`、打包脚本与 `一键打包.bat`，因此产物体积很小（源码载荷约 2–5 MB + 部署 EXE 约 60–90 MB）。

---

## 8. 端到端 6 阶段处理流水线与 OS 子进程显存硬隔离

为彻底避免 Windows 8 GB 显存下多个深度学习运行时在同一进程中互相抢占 CUDA Arena 导致显存泄漏或 OOM，`pipeline.py` 将 GPU 密集阶段拆分为 **独立 OS 子进程（`worker_runner.py --stage ...`）** 执行；每阶段子进程退出后由操作系统彻底回收全部显存，再通过 `_wait_vram_settle()` 确认显存回落后才拉起下一阶段。

```mermaid
flowchart LR
    S0["阶段 0: 导入质检<br/>(pipeline.import_batch_images<br/>增量跳过已注册 rel_path)"] --> S1["阶段 1: GPU OCR<br/>(子进程 --stage ocr<br/>PP-OCRv5 mobile + 空白/红章/缩略图)"]
    S1 --> S2["阶段 2: 向量聚份<br/>(子进程 --stage embed<br/>bge-small-zh-v1.5 + L1/L2 聚份)"]
    S2 --> S3["阶段 3: 重排精聚<br/>(子进程 --stage rerank<br/>bge-reranker-v2-m3 FP16 + L3 页序)"]
    S3 --> S4["阶段 4: LLM 精判<br/>(子进程 --stage llm<br/>Qwen3-4B: L4 裁决 + 整份首尾送审<br/>+ 剔除二次复核 + 子目防跨类)"]
    S4 --> S5["阶段 5: 规则编号<br/>(sort_and_assign_codes<br/>+ 清理 stage2_work 临时 JSON)"]
    S5 --> S6["阶段 6: 人工复核与双轨导出<br/>(Web 复核台 / 相似簇 / 热重算 /<br/>纸质四表+分层图 / 无损 PDF)"]
```

> 说明：阶段 4 的视觉大模型（VLM）兜底插件（`app/core/vlm_plugin.py`）当前为占位打标机制，在 `config/settings.yaml` 中 `vlm_fallback.enabled: false`，仅对低 OCR 置信度（`< 0.72`）或高红章遮挡（`>= 0.035` 且低置信比例 `>= 0.20`）页面打标为 `vlm_queued`，可按需挂载独立 GPU 子进程。

### 关键模型与固化参数表（来源：`config/settings.yaml`）

| 模块 | 锁定模型 / 路径（相对 `runtime/`） | 关键参数 |
|---|---|---|
| GPU OCR | `PP-OCRv5 mobile`（`RapidOCR`） | `use_cls: false`、`cudnn_conv_algo_search: "HEURISTIC"`、`arena_extend_strategy: "kSameAsRequested"`、`gpu_mem_limit_mb: 3584`、`decode_prefetch_workers: 4`、`prefetch_queue_size: 8`、`thumb_max_side: 360`、`enable_osd: true` |
| Embedding | `models/embedding/bge-small-zh-v1.5/onnx/model.onnx` | `max_length: 512`、`batch_size: 16`、float16 归一化向量落盘 `ocr_blobs.db` |
| Reranker | `models/reranker/bge-reranker-v2-m3-ONNX/onnx/model_fp16.onnx` | `max_length: 384`、`batch_size: 8`、动态 padding + 邻接矩阵求解 |
| 主精判 LLM | `models/llm/Qwen3-4B-Instruct-2507-Q4_K_M.gguf` | `-ngl 99 -c 24576 -np 4 -ctk q8_0 -ctv q8_0 -b 1024 -ub 512 --flash-attn on --cache-reuse 256 --kv-unified --jinja --metrics`；`max_tokens: 1536`、`temperature: 0.1`、`presence_penalty: 0.0`；整份首尾拼接 `max_material_chars: 3200`（`head_keep_chars: 1800` / `tail_keep_chars: 1200`） |
| 聚份重排阈值 | `reorder` | `l2_attach_threshold: 0.48`、`l2_ambiguous_margin: 0.08`、`l3_low_edge_threshold: 0.45`、`enable_l4_llm: true` |

---

## 9. 双库 SQLite（`state.db` + `ocr_blobs.db`）表结构与状态流转

每个批次在 `workspaces/<batch_id>/` 下独立维护两座 **WAL 模式** SQLite 数据库（`synchronous=NORMAL`、`foreign_keys=ON`、`busy_timeout=30000`），实现轻量元数据与大体积 OCR/向量物理分离：

```text
workspaces/<batch_id>/
├── state.db                # 轻量元数据与状态机（WAL）
├── ocr_blobs.db            # zlib 压缩 OCR 坐标行 + float16 归一化向量
├── thumbs/                 # 缩略图缓存目录
├── logs/                   # progress_events.jsonl 及各阶段日志（stage2_work 临时 JSON 在 Stage 5 后自动清理）
└── exports/                # 兼容历史批次内导出目录
```

### 9.1 `state.db`（7 张表）

| 表名 | 职责 | 关键字段与索引 |
|---|---|---|
| `batches` | 批次全局元数据与流水线状态 | `batch_id (PK)`, `name`, `input_root`, `mode (bulk\|incremental)`, `status`, `current_stage`, `progress_json`, `rules_version`, `last_error` |
| `persons` | 人员卷摘要与异常统计 | `person_id (PK)`, `batch_id`, `folder_name`, `expected_name`, `dominant_name`, `whole_folder_mismatch`, `page_count`, `blank_count`, `foreign_count`, `foreign_confirmed`, `review_pending_count`, `stage_status`, `export_status`；`UNIQUE(batch_id, folder_name)` |
| `pages` | 单页图像质检、版面、异人与人工锁 | `page_id (PK)`, `batch_id`, `person_id`, `rel_path`, `abs_path`, `rotation_deg`, `is_blank`, `blank_reason`, `is_duplicate`, `has_red_seal`, `red_seal_ratio`, `merged_title`, `corner_badges_json`, `header_text`, `footer_text`, `explicit_page_no/total`, `detected_names_json`, `is_foreign`, `foreign_confirmed`, `date_candidates_json`, `table_cols_json`, `preview_200`（限长 200 字）, `thumb_rel_path`, `manual_lock`, `lock_level`, `stage_status`；`UNIQUE(batch_id, rel_path)` |
| `clusters` | 相似待复核簇与聚份簇 | `cluster_id (PK)`, `batch_id`, `kind (similar_review\|reorder_doc)`, `label_hint`, `rep_material_id`, `rep_page_id`, `member_count`, `member_ids_json`, `avg_similarity`, `status (pending\|applied\|dismissed)` |
| `materials` | 归档材料（份）结果 | `material_id (PK)`, `batch_id`, `person_id`, `cluster_id`, `sort_seq`, `archive_code`, `category_no ('1'..'10'\|'EXCLUDE'\|NULL)`, `sub_category`, `is_excluded`, `exclude_reason`, `standard_title`, `document_date`, `date_candidates_json`, `person_name_detected`, `name_conflict`, `confidence`, `ambiguous_reason`, `source_stage`, `needs_review`, `follow_status`, `manual_lock`, `lock_level`, `order_source` |
| `material_pages` | 份–页多对一有序映射 | `PRIMARY KEY (material_id, page_id)`, `page_in_doc` |
| `audit_logs` | 全量操作审计流水 | `log_id (PK)`, `batch_id`, `person_id`, `target_type`, `target_id`, `action`, `actor`, `before_json`, `after_json`, `created_at` |

### 9.2 `ocr_blobs.db`（2 张表）

| 表名 | 职责 | 关键字段 |
|---|---|---|
| `ocr_blobs` | zlib 压缩完整 OCR 坐标行 | `page_id (PK)`, `codec ('zlib')`, `raw_bytes`, `compressed_bytes`, `payload (BLOB)` |
| `page_embeddings` | `bge-small-zh-v1.5` 归一化向量 | `page_id (PK)`, `dim`, `dtype ('float16')`, `vector (BLOB)` |

### 9.3 状态流转与批次目录命名

- **批次 `status`**：`pending` → `running` ⇄ `paused` → `review`（就绪待复核）→ `exported`（异常为 `failed`）。
- **页面 `stage_status`**：`imported` → `preprocessed` → `ocred` → `clustered` → `classified`（或打标 `vlm_queued`）→ `done`。
- **工作区命名规则**：新批次通过 `sanitize_batch_dir_name()` 将批次名清洗为安全目录名作为 `batch_id`（重名自动追加 `_2`、`_3`）；兼容读取历史 `b_*` 目录。

---

## 10. 全部 REST + SSE 接口速查表

服务默认绑定 `127.0.0.1:8787`（启动脚本端口被占用时自动向后顺延最多 20 个端口）。

### 10.1 系统与静态资源（`server.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/health` | 健康检查（返回 `status`, `version`, `offline`, `web_exists`, `rules_exists`） |
| `GET` | `/`、`/styles.css`、`/js/*` | 托管本地零 CDN 静态前端 |

### 10.2 批次队列、启停与 SSE 监控（`routes_batches.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/batches` | 获取全部批次列表及富化进度/统计字段 |
| `POST` | `/api/batches` | 新建批次；支持 `reuse_if_exists: bool`，同名同源可复用已有批次并返回 `reused: bool` |
| `GET` | `/api/batches/{batch_id}` | 查询单批次详情与运行时状态 |
| `DELETE` | `/api/batches/{batch_id}` | 安全删除工作区目录（运行中返回 `409`；绝不碰 `input_root`） |
| `POST` | `/api/batches/{batch_id}/start` | 启动后台整档流水线 |
| `POST` | `/api/batches/{batch_id}/pause` | 发送优雅暂停指令 |
| `POST` | `/api/batches/{batch_id}/resume` | 触发断点续传 |
| `GET` | `/api/batches/{batch_id}/events` | SSE 实时推送进度、阶段、GPU 遥测与增量去重日志（支持 `once=true`、`since_seq`） |

### 10.3 主复核工作台（`routes_review.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/batches/{batch_id}/persons` | 分页筛选人员列表（`filter=all\|foreign\|pending`、`search`） |
| `GET` | `/api/persons/{person_id}/workspace` | 获取单人完整正式材料树、剔除隔离池及异人门禁状态 |
| `GET` | `/api/pages/{page_id}/image` | 图像流（`kind=full\|thumb`、`rotation=0\|90\|180\|270`，原图零改动） |
| `POST` | `/api/pages/{page_id}/rotate` | 记录页面无损旋转角度（0/90/180/270） |
| `POST` | `/api/pages/{page_id}/confirm-foreign` | 确认/取消异人页警告并在解决时自动解除整卷错名标 |
| `POST` | `/api/materials/reorder` | 拖拽排页 / 跨份移动页面 |
| `POST` | `/api/materials/split` | 从指定页（非第 1 页）拆出新份 |
| `POST` | `/api/materials/merge` | 合并选中的多份材料 |
| `POST` | `/api/materials/transfer` | 逻辑划转单页、单份或整卷异人页至同批次另一人（原图绝对只读） |
| `PATCH` | `/api/materials/{material_id}` | 编辑类别、子目、档号、题名、日期、跟随态、锁定级别；传 `name_conflict=0` 联动解除异人标记 |
| `POST` | `/api/materials/{material_id}/lock` | 设置无锁（0）/ 黄锁（1）/ 红锁（2） |
| `POST` | `/api/materials/{material_id}/exclude` | 移入剔除隔离池（同步确认关联异人页并尝试解除整卷错名阻断） |
| `POST` | `/api/materials/{material_id}/restore` | 从剔除隔离池恢复归档 |

### 10.4 相似异常簇（`routes_clusters.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/batches/{batch_id}/similar-clusters` | 基于持久化 float16 向量对标黄待复核材料聚类（`threshold=0.5..0.99`） |
| `POST` | `/api/batches/{batch_id}/similar-clusters/{cluster_id}/apply` | 一键批量改类或剔除整簇（自动跳过 `manual_lock` 锁定件） |

### 10.5 规则热配置（`routes_rules.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/rules/current` | 读取当前 `rules_default_2018.yaml` 与解析字典 |
| `POST` | `/api/rules/validate` | 校验 YAML 语法、占位符及二级子目编码合法性/防跨大类重复 |
| `PUT` | `/api/rules/current` | 校验通过后自动备份旧版至 `rules_history/` 并保存新规则（非法返回 `400`） |
| `GET` | `/api/rules/history` | 列出最近 50 份历史规则快照 |
| `POST` | `/api/rules/rollback` | 回滚至指定历史快照（回滚前先备份当前版本） |
| `POST` | `/api/rules/recompute/{batch_id}` | 触发全批次秒级热重算（优先 `core.pipeline.recompute_batch_rules`，保护 `manual_lock`） |

### 10.6 双轨导出与本机目录工具（`routes_export.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/batches/{batch_id}/exports` | 导出前检查异人门禁与历史导出文件列表 |
| `POST` | `/api/batches/{batch_id}/export` | 执行双轨无损导出；支持可选 `output_root`（禁入 `input_root`）、`person_id`、`allow_unconfirmed_foreign`；返回 `batch_name`、`export_root_dir`、`exports_dir`、`link_mode_summary`、`paper`、`pdf` |
| `POST` | `/api/export/pick-dir` | 独立子进程调用 Windows 原生 `tkinter.filedialog.askdirectory`（无 GUI 返回 `unsupported: true`） |
| `POST` | `/api/export/open-dir` | 校验目录存在后调用 `os.startfile` 拉起资源管理器打开导出目录 |

---

## 11. Web 可视化复核台 4 大视图与双轨导出说明

1. **批次与监控（`#view-batches`）**：
   - 新建批次时自动检测同 `name` + 同 `input_root`，弹窗提示直接打开复用或另建新批次；
   - 左侧批次卡片内置「删除」按钮（二次确认声明绝不改动原始档案，运行态返回 409 拦截）；
   - 右侧展示 6 项核心 KPI、总权重平滑进度条、当前处理卷/文件名、7 步阶段胶囊、实时 SVG 显存/温度曲线、增量去重日志控制台及完成横幅一键跳转复核台。
2. **主复核工作台（`#view-review`）**：
   - 左栏：异常优先 / 异人预警 / 全量人员分页队列与搜索；
   - 中栏：高清原图预览画布（滚轮缩放、拖拽平移、适配/全屏、无损 ±90° 旋转、快捷键 `←/→/0/F/R/Esc`），异人串页置顶三按钮横幅（是本人保留 / 非本人剔除 / 转给另一人）；
   - 右栏：一级大类 → 二级材料份（带子目徽标与锁标）→ 三级页条折叠树，支持多选、跨份拖拽排页、拆/合份、双击编辑属性、右键快捷菜单及底部剔除隔离池恢复。
3. **相似簇批确认（`#view-clusters`）**：按相似度阈值聚合标黄待复核材料，核对代表样图后一键批量改类或剔除整簇（自动跳过红/黄锁）。
4. **规则热配置（`#view-rules`）**：可视化编辑编号模板、多日期排位、剔除词、第 10 类置首置末锚点、1–10 任意大类二级子目折叠手风琴卡片（支持动态撑开滚动不穿模）与高级 YAML 原文双向同步；支持校验、快照回滚与秒级热重算。
5. **双轨无损导出弹窗（`#modal-export`）**：
   - 支持「导出目标文件夹」输入与「浏览选择…」原生弹窗（记住上次路径到 `localStorage`），留空默认导出至 `exports/<批次名称>/`，填写则自动新建 `<所选目录>/<批次名称>/`；
   - 导出完成显示美化中文统计卡片（高亮最终路径 + **复制路径** + **打开导出文件夹**、轨道 A/B KPI 与硬链接/跨盘复制提示、可折叠各人员明细表，绝不裸贴原始 JSON）；
   - **轨道 A（纸质整档包）**：`排序后档案/<人员>/` 下生成 UTF-8 BOM 四表（`卷内目录.csv`、`页码对照表.csv`、`分拣作业单.csv`、`剔除清单.csv`）及分层 `排序图片/<大类目录>/[<子目编码_子目名>/]<序号>_<档号>_<题名>_p01.<ext>`（`页码对照表.csv` 同步记录相对子路径，同盘硬链接零额外占盘）；
   - **轨道 B（电子归档 PDF）**：`电子归档/<人员>/<大类>/[<子目>/]<档号>_<题名>.pdf`（`img2pdf` 原字节无损封装，旋转页先转正）及全局 `archive_manifest.csv`。

---

## 12. 规则热配置 YAML 说明

`config/rules_default_2018.yaml` 核心段落：

- `subcategories`：1–10 任意大类均可自定义二级子目（默认预置第 4 类 `4-1..4-4` 与第 9 类 `9-1..9-4`），`sanitize_sub_category()` 严格禁止跨大类错挂；
- `numbering`：`default_format`（`{cat}-{seq}`）、`sub_category_format`（`{cat}-{sub_idx}-{seq}`）、`three_level_categories`、`three_level_format`（`{cat}-{seq}-{page_seq}`）、`respect_manual_lock`；
- `date_policy`：`multi_date_priority`、`missing_date_position`、`ignore_roles`、`category_10_anchors`（置首/置末锚点）；
- `priority_overrides`：二字白名单（如 `自传`/`奖状`）、角标优先（如 `审查专用` 归第 5 类）、可重复续页标题；
- `exclude_rules`：`drop_by_title`、`talk_record_policy`（同本人谈话剔除 / 同他人谈话保留第 6 类）、`divider_page_policy`（类目标题分隔页自动剔除）；
- `unit_custom` / `categories` / `logical_order` / `zone_weights` / `review`：单位专属抬头、十大类权重词库、逻辑排序、分区加权与直通阈值。

---

## 13. 常用启动与打包命令速查

```powershell
# 1. 生产一键启动（双击 开始整理V2.bat 或命令行执行；自动顺延端口并拉起浏览器）
.\开始整理V2.bat

# 2. 手动加载隔离环境并无浏览器启动指定端口
. .\.env.v2.ps1
pwsh -NoProfile -File scripts\launch_web.ps1 -Port 8787 -NoBrowser

# 3. 开发者本地准备运行资产（开源仓库场景）
pwsh -NoProfile -File tools\setup_env.ps1
runtime\.venv\Scripts\python.exe tools\download_models.py
runtime\.venv\Scripts\python.exe tools\download_models.py --verify-only
runtime\.venv\Scripts\python.exe tools\deploy_wizard\app.py --check-only

# 4. 开发者一键打包最小可用交付包（弹窗选 ZIP 保存目录 -> 检查目标盘剩余 >= 1 GB -> 构建部署 EXE 与最小包 ZIP -> 自动清理暂存）
.\一键打包.bat

# 5. 命令行构建部署 EXE / 校验 / 打包（ZIP 默认输出到 <仓库根>\dist\）
pwsh -NoProfile -File scripts\build_deploy_exe.ps1
pwsh -NoProfile -File scripts\package_offline.ps1 -DryRun
pwsh -NoProfile -File scripts\package_offline.ps1 -OutputDir .\dist -ZipOutputDir .\dist
pwsh -NoProfile -File scripts\package_offline.ps1 -OutputDir .\dist -KeepStaging

# 6. 客户解压交付包后首次部署与环境体检（GUI 向导；支持 --check-only 静默自检）
<解压目录>\干部人事档案智能整档V2.0\1_一键部署与环境体检.exe
<解压目录>\干部人事档案智能整档V2.0\1_一键部署与环境体检.exe --check-only
#    注：交付包解压后根目录包含 1_一键部署与环境体检.exe、开始整理V2.bat、使用说明.txt、README.md、.env.v2.ps1、app/、web/、config/、scripts\
#    首次使用必须先完成部署（生成 runtime\）；部署完成后直接双击 开始整理V2.bat 即可启动，移动目录时会自动修复便携 Python 路径
```

> 最小交付包成品 ZIP 与默认输出目录 `dist\`、构建中间产物 `.cache\` 均被 `.gitignore` 忽略，不会进入版本控制。

---

## 14. 二次开发避坑清单与测试命令

### 14.1 必读避坑清单

1. **Windows cuDNN 子库路径与回退**：必须先调用 `app/core/ocr.py` 中的 `register_nvidia_dll_dirs()` / `preload_cuda_and_verify()` 将 `.venv\Lib\site-packages\nvidia\*\bin` 加入 `PATH` 和 `os.add_dll_directory()`；`cudnn_conv_algo_search` **必须为 `"HEURISTIC"`**（`"DEFAULT"` 在 cuDNN 9.x 下明显更慢），并配置 `arena_extend_strategy="kSameAsRequested"` 防 8 GB 显存被 Arena 顶爆。
2. **`llama-server` 必开 `--kv-unified` 与 Schema 正则**：启动参数固化 `--kv-unified`、`max_tokens=1536`；JSON Schema 禁止使用 `\d` 转义（改用 `[0-9]`），`date_candidates` 设 `maxItems: 12` 防目录页截断。`--cache-reuse 256` 会关闭跨槽共享（但保留单槽 LCP 命中），若后续调优 4 槽吞吐可专项对比。
3. **`upsert_page()` 冲突更新与增量导入**：`ON CONFLICT(batch_id, rel_path) DO UPDATE` 必须显式更新 `is_blank`、`blank_reason`、`is_duplicate`、`rotation_deg`（保护 `manual_lock > 0`）与 `stage_status`；`import_batch_images()` 须跳过已注册 `rel_path`，防断点续传将空白页或已完成页重置。
4. **防跨大类子目串号与 LLM 二次剔除**：所有写入或编号前必须经 `rules_engine.sanitize_sub_category(cat_no, sub_category)` 校验；LLM 输出后必须经过 `normalize_standard_title()` 与 `rules._check_exclude()` 二次复核，防止误放行已命中剔除规则的材料。
5. **原图绝对只读与安全删除**：任何新接口绝不可修改 `input_root` 下文件；导出目录禁止位于 `input_root` 内；删除工作区必须严格校验位于 `workspaces/` 根目录内部防路径穿越。
6. **保留 `thumbs/` 机制与零外部依赖**：复核台列表依赖 `thumbs/` 缩略图流降低带宽与解码开销，勿删除；前端严格禁止引入任何外部 HTTP/HTTPS CDN、字体或 npm 构建链。
7. **Grid 布局与 Flex 防坍缩**：规则页 `.rules-grid` 需保持 `grid-auto-rows: max-content;` 与 `.rules-grid > .card { min-height: auto; height: auto; }`；可折叠树容器（`.cat-accordion`、`.subcat-accordion`、`.subcat-acc-body` 等）必须显式 `flex-shrink: 0;`。
8. **真实扫描件补测提醒**：当前内置验证样本为高清电子合成 PNG，正式大规模批处理前需使用真实物理扫描件完成全链路补测，并将 `worker_runner.py` 直通层接上 `bge-small` 双条件校验。
9. **部署向导与打包相关**：`tools/model_sources.json` 是运行时下载的唯一事实来源（部署 EXE 与 `tools/download_models.py` 共用），修改模型地址 / 大小 / SHA256 只需改这一处并重新构建 EXE；`tools/deploy_wizard/` 源码只依赖 Python 标准库，禁止引入 `app/` 业务包或第三方 SDK；下载失败时注意保留 `runtime\.cache\downloads\*.part` 以支持续传；部署校验要求 `CUDAExecutionProvider` 可用与 `llama-server.exe`、全部模型哈希一致，修改 `requirements.txt` 后需重新打包部署 EXE。

### 14.2 自动化测试命令

```powershell
# 1. 纯 CPU 核心单元测试（db/upsert_page、layout、子目清洗、批次命名与删除、分层图片导出等）
runtime\.venv\Scripts\python.exe tests\test_core_cpu.py

# 2. Web / API 全链路冒烟测试（全量 py_compile、零 CDN、node --check、DOM ID 匹配、REST/SSE/导出/DELETE）
runtime\.venv\Scripts\python.exe tests_ui\test_api_smoke.py

# 3. 部署向导命令行自检（不下载、不修改系统；检查系统/显卡/磁盘/网络/下载清单/依赖清单/uv）
runtime\.venv\Scripts\python.exe tools\deploy_wizard\app.py --check-only

# 4. 运行时文件完整性校验（本地已有模型与 llama.cpp 压缩包/解压结果）
runtime\.venv\Scripts\python.exe tools\download_models.py --verify-only
```

---

## 15. License

- **本项目源代码**采用 [Apache License 2.0](../LICENSE) 授权，详见根目录 `LICENSE` 文件（开源仓库附带；最小交付包默认不包含 `LICENSE`，以 README 声明与 GitHub 仓库为准）。
- **第三方模型与推理组件**（包括 PP-OCRv5 mobile、bge-small-zh-v1.5、bge-reranker-v2-m3、Qwen3-4B-Instruct-2507、`llama.cpp` 及其 CUDA/cuDNN 依赖等）**不随本仓库与最小交付包分发**，均由使用者在部署或本地准备阶段从上游/镜像下载，遵循各自上游项目的许可证与使用条款；使用、下载或分发前请自行核对对应上游仓库的许可声明。
