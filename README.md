# 干部人事档案智能整档复核台 V2.0

面向干部人事档案「一人一文件夹」扫描图像的本地智能整档与人工复核系统：**OCR + 本地 LLM 推理**，首次部署后即可完全离线运行，全栈 Windows 本地部署，无需 Node 构建、无外部 CDN。

---

## 快速开始

### 方式一：一键部署（面向非程序员）

适用于 Windows 10/11 x64 + NVIDIA 显卡（CUDA 12）用户，无需安装 Python 或配置环境。

1. 从 [Releases](https://github.com/shi0tsuki/archive-v2/releases/latest) 下载最新最小交付包（Release 附件名为 `archive-v2-v2.0.0-minimal-deploy-bundle-*.zip`，解压后目录为 `干部人事档案智能整档V2.0/`），也可使用仓库内打包脚本自行生成（见下方“打包最小交付包”）。
2. 解压到非系统盘（建议预留 ≥ 15 GB 空间），双击 `1_一键部署与环境体检.exe`。
3. 程序会自动完成环境自检，并从国内免代理镜像（ModelScope / hf-mirror / gh-proxy / 清华 PyPI）联网下载约 8 GB 运行时（模型、llama.cpp、便携 Python 与依赖），全程显示进度条与日志。
4. 部署完成后点击「启动软件」，或双击 `开始整理V2.bat` 即可使用。

> 部署过程支持**暂停 / 继续**与**终止**；终止或部署完成后会自动清理临时下载文件。首次部署需联网，完成后可完全断网运行。

### 方式二：源码运行（面向开发者）

环境前提：Windows 10/11 x64、NVIDIA 显卡驱动（CUDA 12）、已安装 [uv](https://docs.astral.sh/uv/)（如 `winget install --id=astral-sh.uv`）。

```powershell
# 1. 准备便携 Python 3.12、虚拟环境与依赖（写入本地 runtime\，已加入 .gitignore）
powershell -NoProfile -ExecutionPolicy Bypass -File tools\setup_env.ps1

# 2. 下载模型与 llama.cpp 推理引擎（国内镜像，自动校验 SHA256）
runtime\.venv\Scripts\python.exe tools\download_models.py

# 3. 启动 Web 复核台（自动选择端口并打开浏览器）
开始整理V2.bat
```

部署向导自检（不下载、不修改系统）：

```powershell
runtime\.venv\Scripts\python.exe tools\deploy_wizard\app.py --check-only
```

### 打包最小交付包

```powershell
# 交互式一键打包：弹窗选择输出目录，生成 干部人事档案智能整档V2.0_部署包_<日期>.zip
一键打包.bat

# 或命令行打包（支持 -DryRun 仅统计、-OutputDir、-KeepStaging）
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts\package_offline.ps1
```

最小交付包只包含部署与启动所需文件（`app/`、`web/`、`config/`、启动脚本、部署 EXE、`使用说明.txt`、`README.md` 等），不包含 `runtime/`、`tools/`、`tests/` 与打包脚本；运行时由部署 EXE 在客户机联网下载。

---

## 项目简介

系统依据 2018 年《干部人事档案工作条例》第十九条及可热更新 YAML 规则，对按「一人一文件夹」组织的扫描档案图像执行：

**空白/废页过滤 → GPU RapidOCR → 匿名乱序四层漏斗聚份与页序重排 → 前置直通 + Qwen3-4B 精判 → 规则自动编号 → Web 可视化复核 → 双轨无损导出**

### 核心特性

- **本地 OCR + LLM 推理**：GPU RapidOCR、ONNX 向量/重排模型、Qwen3-4B GGUF（llama.cpp CUDA），无云端依赖。
- **智能聚份与页序重排**：四层匿名漏斗聚类，支持异人串页检测与页序恢复。
- **规则引擎热更新**：十大类国标规则 YAML 可配置，支持编号模板、子目清洗、剔除词、类目隔页与历史回滚。
- **Web 可视化复核台**：批次队列与实时进度、单人复核工作台、相似异常簇批量确认、规则热配置。
- **双轨无损导出**：纸质四表 CSV + 按大类/子目分层排序图片；电子多页 PDF + 总台账。
- **断点续传与显存隔离**：双库 SQLite（`state.db` + `ocr_blobs.db`），OS 子进程按阶段硬隔离 GPU 显存。
- **安全与离线**：原图绝对只读、缓存全部重定向至项目内目录、前端零 CDN、零 Node 构建。

### 技术栈

Python 3.12 · FastAPI · Uvicorn · ONNX Runtime GPU · RapidOCR · llama.cpp · SQLite WAL · 原生 HTML5 / CSS3 / ES Modules

---

## 目录结构

```text
archive/
├── app/                 # 后端核心（OCR、重排、规则、LLM、流水线、API、导出）
├── web/                 # Web 复核台（原生 HTML/CSS/JS，零构建）
├── config/              # 运行参数、规则 YAML、分类 JSON Schema
├── scripts/             # 启动、部署体检、EXE 构建与打包脚本
├── tools/               # 环境初始化、模型下载、部署向导源码
├── tests/               # 核心单元测试
├── tests_ui/            # Web / API 全链路冒烟测试
├── docs/                # 开发与运维详细文档
├── runtime/             # 本地运行资产（模型/venv/llama.cpp，不入库，自动生成）
├── 开始整理V2.bat        # 启动入口
└── 一键打包.bat          # 生成最小可用交付包
```

## 文档与许可

- [开发与运维详细说明](https://github.com/shi0tsuki/archive-v2/blob/main/docs/DEVELOPMENT.md)：架构、目录、下载清单、部署向导、流水线、数据库、API、规则、避坑与测试。
- [Apache License 2.0](https://github.com/shi0tsuki/archive-v2/blob/main/LICENSE)

## 反馈与贡献

欢迎通过 [GitHub Issues](https://github.com/shi0tsuki/archive-v2/issues) 反馈问题、提出建议或提交 Pull Request。
