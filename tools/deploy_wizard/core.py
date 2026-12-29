#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""干部人事档案智能整档 V2.0 部署向导核心逻辑（GUI 与命令行共用，仅依赖标准库）。

职责：
- 路径解析：区分 PyInstaller 打包运行（frozen）与源码运行，定位安装包根目录、
  资源目录（内嵌 model_sources.json / requirements.txt / uv.exe）与 runtime 目录；
- 环境自检 self_check：Windows 64 位、NVIDIA 显卡与显存、磁盘剩余空间、联网连通性；
- 完整部署 run_deploy：自检 → 定位 uv → 下载 llama.cpp → 安装 Python 环境 →
  下载模型 → 固化便携启动器 → 最终校验 → 桌面快捷方式 → 写部署日志（全部步骤幂等）；
- 最终校验 final_check：虚拟环境 Python 导入核心依赖、CUDA 执行提供者、llama-server.exe
  与全部模型文件大小 / SHA256 校验；
- 命令行体检 check_only：仅执行自检与资源检查，不下载、不修改系统，返回退出码。

所有缓存 / 临时目录均重定向到 <安装目录>/.cache 与 runtime/.cache，绝不写入 C 盘用户目录。
"""

from __future__ import annotations

import atexit
import ctypes
import json
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:  # 作为包导入（deploy_wizard.core / tools.deploy_wizard.core）
    from . import downloader
except ImportError:  # 直接运行 app.py 时同目录模块导入
    import downloader  # type: ignore

# 向导版本号（--version 与日志使用）
VERSION = "2.0.0"

# 自检阈值
MIN_GPU_MEMORY_MIB = 7500
MIN_FREE_GB_BLOCK = 10
MIN_FREE_GB_WARN = 15
NETWORK_CHECK_URL = "https://www.modelscope.cn"
DEFAULT_ONNXRUNTIME_GPU_VERSION = "1.26.0"

# 最终校验需要导入的运行时包；OPTIONAL_MODULES 仅警告不阻断
IMPORT_MODULES = (
    "fastapi",
    "uvicorn",
    "onnxruntime",
    "rapidocr",
    "img2pdf",
    "yaml",
    "tokenizers",
    "httpx",
)
OPTIONAL_MODULES = ("httpx",)

# 固化启动器时从真实 CPython 目录复制的文件
LAUNCHER_FILES = (
    "python.exe",
    "pythonw.exe",
    "python3.dll",
    "python312.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
)

# 桌面快捷方式名称
SHORTCUT_NAME = "干部人事档案智能整档 V2.0"

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) archive-deploy-wizard/1.0"

# 部署步骤定义：(步骤ID, 所属阶段1-4, 中文标题, 进度权重)
_STEP_DEFS = (
    ("self_check", 1, "环境自检", 4),
    ("locate_uv", 1, "定位 uv 工具", 1),
    ("llama_cpp", 2, "下载推理引擎 llama.cpp", 10),
    ("python_env", 3, "安装 Python 运行环境", 30),
    ("models", 2, "下载模型文件", 45),
    ("finalize_launcher", 3, "固化便携 Python 启动器", 2),
    ("final_check", 4, "部署校验", 6),
    ("shortcut", 4, "创建桌面快捷方式", 1),
    ("write_log", 4, "保存部署日志", 1),
)

STEPS: List[dict] = [
    {"id": sid, "index": index, "stage": stage, "title": title, "weight": weight}
    for index, (sid, stage, title, weight) in enumerate(_STEP_DEFS, 1)
]
_STEP_MAP: Dict[str, dict] = {s["id"]: s for s in STEPS}

# 进度回调：progress_cb(总进度百分比 0-100, 当前任务/日志文本)
ProgressCallback = Callable[[float, str], None]
# 日志回调：log_cb(单行中文日志)
LogCallback = Callable[[str], None]
# 步骤回调：step_cb(步骤ID, 状态 running/done/failed/skipped, 说明)
StepCallback = Callable[[str, str, str], None]


class _StepFailed(RuntimeError):
    """内部异常：标记某个部署步骤失败，message 为中文说明。"""


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------


def is_frozen() -> bool:
    """是否运行在 PyInstaller 打包后的 EXE 中。"""
    return bool(getattr(sys, "frozen", False))


def get_package_root() -> Path:
    """安装（交付包）根目录：EXE 模式为可执行文件所在目录，源码模式为仓库根目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_resource_dir() -> Path:
    """内嵌资源目录：EXE 模式为 PyInstaller 解包目录，源码模式为仓库根目录。"""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_runtime_root(package_root: Optional[Path] = None) -> Path:
    """运行时资产目录：<安装目录>/runtime。"""
    root = Path(package_root) if package_root is not None else get_package_root()
    return Path(root) / "runtime"


def get_requirements_path(package_root: Optional[Path] = None) -> Optional[Path]:
    """定位 requirements.txt：优先资源目录（EXE 内嵌），其次交付包根目录。"""
    candidates: List[Path] = [get_resource_dir() / "requirements.txt"]
    base = Path(package_root) if package_root is not None else get_package_root()
    candidates.append(base / "requirements.txt")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _find_manifest_path() -> Optional[Path]:
    """返回实际加载到的 model_sources.json 路径（复用下载器的候选顺序）。"""
    for candidate in downloader._manifest_candidates():
        if candidate.is_file():
            return candidate
    return None


def locate_uv(package_root: Optional[Path] = None) -> Optional[Path]:
    """定位 uv 可执行文件。

    - EXE 模式：使用 PyInstaller 内嵌在资源目录下的 uv.exe；
    - 源码模式：优先 PATH 中的 uv，其次 %USERPROFILE%\\.local\\bin\\uv.exe。
    """
    if is_frozen():
        candidate = get_resource_dir() / "uv.exe"
        return candidate if candidate.is_file() else None
    found = shutil.which("uv")
    if found:
        return Path(found)
    fallback = Path.home() / ".local" / "bin" / "uv.exe"
    if fallback.is_file():
        return fallback
    return None


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _creation_flags() -> int:
    """Windows 下隐藏子进程控制台窗口。"""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def _format_bytes(num: Optional[int]) -> str:
    """把字节数格式化为易读字符串。"""
    if num is None:
        return "未知大小"
    try:
        value = float(num)
    except (TypeError, ValueError):
        return str(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} TB"


def _tail(text: Optional[str], limit: int = 400) -> str:
    """截取命令输出的末尾若干字符，用于错误提示。"""
    raw = (text or "").strip()
    if len(raw) <= limit:
        return raw
    return "..." + raw[-limit:]


def _run_capture(cmd: List[Any], timeout: float = 30.0) -> Tuple[int, str]:
    """执行命令并一次性捕获合并输出（用于 nvidia-smi / uv --version 等短命令）。"""
    try:
        completed = subprocess.run(
            [str(c) for c in cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_creation_flags(),
        )
    except subprocess.TimeoutExpired:
        return -1, f"执行超时（{timeout:.0f} 秒）"
    except OSError as exc:
        return -1, str(exc)
    return completed.returncode, completed.stdout or ""


# 当前活跃子进程表（用于终止/关闭窗口时强制结束整个进程树，避免 uv.exe 等残留继续下载）
_ACTIVE_PROC_LOCK = threading.Lock()
_ACTIVE_PROCS: Dict[int, subprocess.Popen] = {}


def _register_active_proc(proc: subprocess.Popen) -> None:
    with _ACTIVE_PROC_LOCK:
        _ACTIVE_PROCS[int(proc.pid)] = proc


def _unregister_active_proc(proc: subprocess.Popen) -> None:
    with _ACTIVE_PROC_LOCK:
        _ACTIVE_PROCS.pop(int(proc.pid), None)


def _kill_process_tree(pid: int) -> None:
    """强制结束指定进程及其全部子进程（Windows 使用 taskkill /T /F）。"""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=_creation_flags(),
                timeout=15,
            )
        else:
            os.kill(int(pid), 9)
    except Exception:
        pass


def terminate_active_processes() -> int:
    """强制结束当前所有活跃子进程及其进程树，返回处理数量。

    供“终止部署”按钮与关闭窗口时调用，确保不会留下 uv.exe 等后台下载进程。
    """
    with _ACTIVE_PROC_LOCK:
        procs = list(_ACTIVE_PROCS.values())
    for proc in procs:
        try:
            if proc.poll() is None:
                _kill_process_tree(int(proc.pid))
        except Exception:
            pass
    for proc in procs:
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    with _ACTIVE_PROC_LOCK:
        _ACTIVE_PROCS.clear()
    return len(procs)


atexit.register(terminate_active_processes)


def _suspend_process(proc: subprocess.Popen) -> bool:
    """暂停进程（Windows 使用 NtSuspendProcess），失败返回 False。"""
    if sys.platform != "win32":
        return False
    try:
        PROCESS_SUSPEND_RESUME = 0x0800
        kernel32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(proc.pid))
        if not handle:
            return False
        try:
            return int(ntdll.NtSuspendProcess(handle)) == 0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _resume_process(proc: subprocess.Popen) -> bool:
    """恢复被暂停的进程（Windows 使用 NtResumeProcess），失败返回 False。"""
    if sys.platform != "win32":
        return False
    try:
        PROCESS_SUSPEND_RESUME = 0x0800
        kernel32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(proc.pid))
        if not handle:
            return False
        try:
            return int(ntdll.NtResumeProcess(handle)) == 0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _run_command(
    cmd: List[Any],
    env: Optional[Dict[str, str]] = None,
    log_cb: Optional[LogCallback] = None,
    cancel_event: Any = None,
    timeout: Optional[float] = None,
    pause_event: Any = None,
) -> Tuple[int, str]:
    """流式执行命令：逐行转发输出到 log_cb，支持取消、暂停与超时；返回 (退出码, 完整输出)。

    - 取消时立即结束整个进程树并返回退出码 -2；
    - 暂停时挂起子进程（NtSuspendProcess），恢复后继续（NtResumeProcess）；
    - 输出读取放在独立线程，主循环每 0.1 秒检查一次取消/暂停/超时，避免阻塞。
    """
    if cancel_event is not None and cancel_event.is_set():
        return -2, "部署已被用户取消"
    while pause_event is not None and pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            return -2, "部署已被用户取消"
        time.sleep(0.1)
    try:
        proc = subprocess.Popen(
            [str(c) for c in cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=_creation_flags(),
            bufsize=1,
        )
    except OSError as exc:
        return -1, str(exc)

    _register_active_proc(proc)
    lines: List[str] = []
    cancelled = False
    timed_out = False
    suspended = False
    deadline = (time.monotonic() + timeout) if timeout else None
    line_queue: "queue.Queue[Optional[str]]" = queue.Queue()

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line_queue.put(raw_line)
        except Exception:
            pass
        finally:
            line_queue.put(None)

    threading.Thread(target=_reader, name="cmd-reader", daemon=True).start()

    def _handle_control() -> bool:
        """检查取消/超时/暂停；返回 True 表示应退出读取循环。"""
        nonlocal cancelled, timed_out, suspended
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            _kill_process_tree(int(proc.pid))
            return True
        if deadline is not None and time.monotonic() > deadline:
            timed_out = True
            lines.append(f"[超时] 命令执行超过 {timeout:.0f} 秒，已终止")
            _kill_process_tree(int(proc.pid))
            return True
        paused = pause_event is not None and pause_event.is_set()
        if paused and not suspended:
            suspended = _suspend_process(proc)
        elif not paused and suspended:
            _resume_process(proc)
            suspended = False
        return False

    try:
        while True:
            if _handle_control():
                break
            try:
                raw_line = line_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if raw_line is None:
                break
            line = raw_line.rstrip("\r\n").replace("\r", " ")
            if line.strip():
                lines.append(line)
                if log_cb is not None:
                    try:
                        log_cb(line)
                    except Exception:
                        pass
        if not cancelled and not timed_out:
            while proc.poll() is None:
                if _handle_control():
                    break
                time.sleep(0.05)
        if proc.poll() is None:
            _kill_process_tree(int(proc.pid))
        try:
            returncode = proc.wait(timeout=5)
        except Exception:
            returncode = -1
    finally:
        if proc.poll() is None:
            _kill_process_tree(int(proc.pid))
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        _unregister_active_proc(proc)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
    if cancelled:
        return -2, "部署已被用户取消"
    if timed_out:
        return -1, "\n".join(lines)
    return returncode, "\n".join(lines)


def _run_uv(
    uv_path: Path,
    args: List[str],
    env: Dict[str, str],
    log_cb: Optional[LogCallback] = None,
    cancel_event: Any = None,
    pause_event: Any = None,
) -> Tuple[int, str]:
    """执行 uv 子命令（自动附加 uv 路径与输出日志）。"""
    cmd = [str(uv_path)] + [str(a) for a in args]
    return _run_command(
        cmd, env=env, log_cb=log_cb, cancel_event=cancel_event, pause_event=pause_event
    )


def _is_reparse_point(path: Path) -> bool:
    """判断目录是否为符号链接 / Junction（避免误选 uv 创建的链接目录）。"""
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _safe_emit(callback: Optional[Callable], *args: Any) -> None:
    """调用回调并忽略回调自身的异常（避免界面问题影响部署主流程）。"""
    if callback is None:
        return
    try:
        callback(*args)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 环境自检
# ---------------------------------------------------------------------------


def _find_nvidia_smi() -> Optional[Path]:
    """定位 nvidia-smi.exe：优先 PATH，其次 System32 与 NVIDIA NVSMI 默认目录。"""
    found = shutil.which("nvidia-smi")
    if found:
        return Path(found)
    if sys.platform == "win32":
        candidates = []
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidates.append(Path(system_root) / "System32" / "nvidia-smi.exe")
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        candidates.append(
            Path(program_files) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
        )
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    return None


def _check_network(url: str = NETWORK_CHECK_URL, timeout: float = 10.0) -> Tuple[bool, str]:
    """检测下载源连通性：先 HEAD，被拒或异常时用 Range GET 兜底；返回 (是否可达, 说明)。"""
    headers = {"User-Agent": _USER_AGENT, "Accept": "*/*"}
    try:
        request = urllib.request.Request(url, method="HEAD", headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            code = getattr(response, "status", None) or response.getcode()
            return True, f"HTTP {code}（{url}）"
    except urllib.error.HTTPError as exc:
        code = getattr(exc, "code", 0)
        try:
            exc.close()
        except Exception:
            pass
        # 服务端可达但拒绝 HEAD（如 403/405）同样视为网络连通
        if code and code < 500:
            return True, f"HTTP {code}（{url}）"
        first_error = f"HTTP {code}"
    except Exception as exc:  # 连接失败、超时、DNS 解析失败等
        first_error = str(exc)

    try:
        request = urllib.request.Request(
            url, headers={**headers, "Range": "bytes=0-0"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            code = getattr(response, "status", None) or response.getcode()
            return True, f"HTTP {code}（{url}）"
    except urllib.error.HTTPError as exc:
        code = getattr(exc, "code", 0)
        try:
            exc.close()
        except Exception:
            pass
        if code and code < 500:
            return True, f"HTTP {code}（{url}）"
        return False, f"{first_error}；HTTP {code}"
    except Exception as exc:
        return False, f"{first_error}；{exc}"


def self_check(
    package_root: Optional[Path] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> dict:
    """环境自检：返回 {"blocking": [...], "warnings": [...], "info": {...}, "messages": [...]}。

    检查项：
    1. 操作系统为 64 位 Windows（否则阻断）；
    2. nvidia-smi 检测 NVIDIA 显卡型号 / 显存 / 驱动（缺失或失败阻断，显存 < 7500 MiB 警告）；
    3. 安装目录所在磁盘剩余空间（< 10 GB 阻断，< 15 GB 警告）；
    4. 下载源网络连通性（失败仅警告，允许稍后重试）。

    progress_cb(百分比, 中文说明) 会在每项检查时回调，便于 GUI 实时展示日志。
    """
    root = Path(package_root) if package_root is not None else get_package_root()
    blocking: List[str] = []
    warnings: List[str] = []
    messages: List[str] = []
    info: Dict[str, Any] = {
        "package_root": str(root),
        "runtime_root": str(root / "runtime"),
    }

    def emit(percent: float, message: str) -> None:
        messages.append(message)
        _safe_emit(progress_cb, float(percent), message)

    # 1. 操作系统与位数
    if sys.platform != "win32":
        msg = f"[阻断] 当前系统不是 Windows（{sys.platform}），本部署向导仅支持 64 位 Windows 10/11。"
        blocking.append(msg)
        emit(10, msg)
    elif struct.calcsize("P") * 8 != 64:
        msg = "[阻断] 当前运行环境为 32 位，无法部署 64 位运行时，请在 64 位 Windows 上运行。"
        blocking.append(msg)
        emit(10, msg)
    else:
        info["os"] = f"Windows {platform.release()}（{platform.version()}）64 位"
        emit(10, f"[通过] 操作系统：{info['os']}")

    # 2. NVIDIA 显卡与驱动
    nvidia_smi = _find_nvidia_smi()
    gpus: List[dict] = []
    if nvidia_smi is None:
        msg = (
            "[阻断] 未检测到 NVIDIA 显卡驱动（找不到 nvidia-smi）。"
            "本软件需要 NVIDIA 独立显卡及已安装的显卡驱动，请安装驱动后重试。"
        )
        blocking.append(msg)
        emit(35, msg)
    else:
        rc, output = _run_capture(
            [
                str(nvidia_smi),
                "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader",
            ],
            timeout=15,
        )
        if rc != 0 or not output.strip():
            msg = (
                f"[阻断] 显卡检测命令 nvidia-smi 执行失败（退出码 {rc}）：{_tail(output, 200)}。"
                "请确认已正确安装 NVIDIA 显卡驱动。"
            )
            blocking.append(msg)
            emit(35, msg)
        else:
            for line in output.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 3:
                    continue
                name, mem_text, driver = parts[0], parts[1], parts[2]
                match = re.search(r"(\d+)", mem_text.replace("MiB", ""))
                memory_mib = int(match.group(1)) if match else 0
                gpus.append(
                    {"name": name, "memory_mib": memory_mib, "driver": driver}
                )
            if not gpus:
                msg = (
                    f"[阻断] 未能解析 nvidia-smi 输出（{_tail(output, 200)}），"
                    "请确认 NVIDIA 显卡及驱动工作正常。"
                )
                blocking.append(msg)
                emit(35, msg)
            else:
                info["gpus"] = gpus
                for gpu in gpus:
                    desc = (
                        f"显卡：{gpu['name']}（显存 {gpu['memory_mib']} MiB，"
                        f"驱动 {gpu['driver']}）"
                    )
                    if 0 < gpu["memory_mib"] < MIN_GPU_MEMORY_MIB:
                        msg = (
                            f"[警告] {desc} 显存低于建议的 {MIN_GPU_MEMORY_MIB} MiB，"
                            "大模型推理可能较慢或出现显存不足。"
                        )
                        warnings.append(msg)
                        emit(35, msg)
                    else:
                        emit(35, f"[通过] {desc}")

    # 3. 目标磁盘剩余空间
    probe_dir = Path(root)
    while not probe_dir.exists() and probe_dir.parent != probe_dir:
        probe_dir = probe_dir.parent
    try:
        usage = shutil.disk_usage(str(probe_dir))
        free_gb = usage.free / (1024 ** 3)
        info["disk_free_gb"] = round(free_gb, 2)
        info["disk_total_gb"] = round(usage.total / (1024 ** 3), 2)
        if free_gb < MIN_FREE_GB_BLOCK:
            msg = (
                f"[阻断] 目标磁盘剩余空间仅 {free_gb:.2f} GB，低于最低要求 "
                f"{MIN_FREE_GB_BLOCK} GB（建议至少 {MIN_FREE_GB_WARN} GB）。"
                "请清理磁盘或更换安装目录后重试。"
            )
            blocking.append(msg)
            emit(60, msg)
        elif free_gb < MIN_FREE_GB_WARN:
            msg = (
                f"[警告] 目标磁盘剩余空间 {free_gb:.2f} GB，低于建议的 "
                f"{MIN_FREE_GB_WARN} GB，部署过程中可能因空间不足失败。"
            )
            warnings.append(msg)
            emit(60, msg)
        else:
            emit(60, f"[通过] 磁盘剩余空间：{free_gb:.2f} GB（{probe_dir}）")
    except OSError as exc:
        msg = f"[警告] 无法读取目标磁盘剩余空间：{exc}"
        warnings.append(msg)
        emit(60, msg)

    # 4. 下载源网络连通性
    reachable, detail = _check_network(NETWORK_CHECK_URL, timeout=10.0)
    info["network_ok"] = reachable
    info["network_detail"] = detail
    if reachable:
        emit(85, f"[通过] 网络连通性：{detail}")
    else:
        msg = (
            f"[警告] 暂时无法访问模型下载源 {NETWORK_CHECK_URL}（{detail}）。"
            "请检查网络连接；本项不阻断部署，可稍后重试。"
        )
        warnings.append(msg)
        emit(85, msg)

    emit(
        100,
        f"环境自检完成：阻断项 {len(blocking)} 个，警告项 {len(warnings)} 个。",
    )
    return {
        "blocking": blocking,
        "warnings": warnings,
        "info": info,
        "messages": messages,
    }


# ---------------------------------------------------------------------------
# Python / uv 环境辅助
# ---------------------------------------------------------------------------


def _build_env(package_root: Path, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """构造隔离环境变量：uv 缓存、便携 Python 目录与临时目录全部指向包内目录。"""
    package_root = Path(package_root)
    runtime_root = package_root / "runtime"
    cache_root = package_root / ".cache"
    dirs = {
        "cache": cache_root,
        "uv": cache_root / "uv",
        "uv_tools": cache_root / "uv-tools",
        "uv_bin": cache_root / "uv-bin",
        "pip": cache_root / "pip",
        "tmp": cache_root / "tmp",
        "python": runtime_root / ".python",
        "deploy_cache": runtime_root / ".cache",
    }
    for directory in dirs.values():
        directory.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.update(
        {
            "UV_CACHE_DIR": str(dirs["uv"]),
            "UV_TOOL_DIR": str(dirs["uv_tools"]),
            "UV_TOOL_BIN_DIR": str(dirs["uv_bin"]),
            "UV_PYTHON_INSTALL_DIR": str(dirs["python"]),
            "UV_PYTHON_INSTALL_MIRROR": "https://gh-proxy.com/https://github.com/astral-sh/python-build-standalone/releases/download",
            "UV_DEFAULT_INDEX": "https://pypi.tuna.tsinghua.edu.cn/simple",
            "PIP_INDEX_URL": "https://pypi.tuna.tsinghua.edu.cn/simple",
            "UV_LINK_MODE": "copy",
            "PIP_CACHE_DIR": str(dirs["pip"]),
            "TMP": str(dirs["tmp"]),
            "TEMP": str(dirs["tmp"]),
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
            "P0_ROOT": str(runtime_root),
            "ARCHIVE_P0_ROOT": str(runtime_root),
            "ARCHIVE_V2_ROOT": str(package_root),
            "ARCHIVE_V2_LLAMA_DIR": str(runtime_root / "bin" / "llama-cpp"),
            "ARCHIVE_V2_MODELS_DIR": str(runtime_root / "models"),
        }
    )
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def _find_cpython_dir(py_base: Path) -> Optional[Path]:
    """在 runtime/.python 下定位真实 CPython 3.12 目录（优先非符号链接目录）。"""
    py_base = Path(py_base)
    if not py_base.is_dir():
        return None
    primary: List[Path] = []
    fallback: List[Path] = []
    try:
        children = sorted(py_base.iterdir(), key=lambda p: p.name, reverse=True)
    except OSError:
        return None
    for item in children:
        try:
            if not item.is_dir():
                continue
        except OSError:
            continue
        if not item.name.lower().startswith("cpython-3.12"):
            continue
        if not (item / "python.exe").is_file() or not (item / "python312.dll").is_file():
            continue
        if _is_reparse_point(item):
            fallback.append(item)
        else:
            primary.append(item)
    if primary:
        return primary[0]
    if fallback:
        return fallback[0]
    return None


def _normalize_pkg_name(name: str) -> str:
    """PEP 503 包名规范化：小写并把 -_. 统一为 -。"""
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def _installed_distributions(site_packages: Path) -> Dict[str, str]:
    """扫描 site-packages 下的 *.dist-info，返回 {规范化包名: 版本}。"""
    result: Dict[str, str] = {}
    site_packages = Path(site_packages)
    if not site_packages.is_dir():
        return result
    try:
        entries = list(site_packages.iterdir())
    except OSError:
        return result
    for item in entries:
        name = item.name
        if not name.lower().endswith(".dist-info"):
            continue
        stem = name[: -len(".dist-info")]
        pkg, sep, version = stem.rpartition("-")
        if not sep or not pkg:
            continue
        result[_normalize_pkg_name(pkg)] = version
    return result


def _requirements_satisfied(site_packages: Path, req_text: str) -> bool:
    """判断 requirements.txt 中列出的依赖是否已全部安装且版本一致。"""
    installed = _installed_distributions(site_packages)
    checked = 0
    for raw_line in req_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = re.match(r"^([A-Za-z0-9_.\-]+)\s*(?:==\s*([^\s;]+))?", line)
        if not match:
            return False
        pkg = _normalize_pkg_name(match.group(1))
        version = match.group(2)
        checked += 1
        if pkg not in installed:
            return False
        if version and installed[pkg].lower() != version.lower():
            return False
    return checked > 0


def _has_cpu_onnxruntime(site_packages: Path) -> bool:
    """判断虚拟环境中是否存在 CPU 版 onnxruntime（onnxruntime-*.dist-info）。"""
    return "onnxruntime" in _installed_distributions(site_packages)


def _onnxruntime_gpu_version(req_text: str) -> str:
    """从 requirements.txt 读取 onnxruntime-gpu 锁定版本，缺省使用 1.26.0。"""
    for raw_line in req_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        match = re.match(r"^onnxruntime-gpu\s*==\s*([^\s;]+)", line, re.IGNORECASE)
        if match:
            return match.group(1)
    return DEFAULT_ONNXRUNTIME_GPU_VERSION


# ---------------------------------------------------------------------------
# 步骤：固化便携启动器
# ---------------------------------------------------------------------------


def finalize_launcher(
    package_root: Optional[Path] = None,
    log_cb: Optional[LogCallback] = None,
) -> dict:
    """固化便携 Python 启动器：复制真实 CPython 启动器与 DLL，并重写 pyvenv.cfg。

    参考 scripts/relocate_runtime.ps1：uv 生成的 python.exe 是硬编码 trampoline，
    这里替换为标准 CPython 启动器，并把 pyvenv.cfg 的 home / executable / command
    写成当前真实绝对 Windows 路径，确保任意盘符与含中文路径均可正常启动虚拟环境。
    重复运行幂等：文件大小一致不重复复制，pyvenv.cfg 内容一致不重复写入。
    """
    root = Path(package_root).resolve() if package_root is not None else get_package_root()
    runtime_root = root / "runtime"
    py_base = runtime_root / ".python"
    venv_root = runtime_root / ".venv"
    scripts_dir = venv_root / "Scripts"
    venv_python = scripts_dir / "python.exe"

    errors: List[str] = []
    warnings: List[str] = []
    copied: List[str] = []
    skipped: List[str] = []

    def log(message: str) -> None:
        _safe_emit(log_cb, message)

    real_dir = _find_cpython_dir(py_base)
    if real_dir is None:
        msg = (
            f"[错误] 未在 {py_base} 中找到便携 CPython 3.12 目录"
            "（cpython-3.12*-windows-x86_64-none），无法固化启动器。"
        )
        errors.append(msg)
        log(msg)
        return {
            "ok": False,
            "errors": errors,
            "warnings": warnings,
            "python_dir": "",
            "venv_python": str(venv_python),
            "copied": copied,
            "skipped": skipped,
        }

    try:
        scripts_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        msg = f"[错误] 无法创建目录 {scripts_dir}：{exc}"
        errors.append(msg)
        log(msg)
        return {
            "ok": False,
            "errors": errors,
            "warnings": warnings,
            "python_dir": str(real_dir),
            "venv_python": str(venv_python),
            "copied": copied,
            "skipped": skipped,
        }

    # 1. 复制标准 CPython 启动器与运行时 DLL（仅复制存在的文件）
    for name in LAUNCHER_FILES:
        src = real_dir / name
        dst = scripts_dir / name
        if not src.is_file():
            skipped.append(name)
            log(f"[跳过] 便携 Python 目录缺少 {name}，不复制")
            continue
        try:
            if dst.is_file() and dst.stat().st_size == src.stat().st_size:
                skipped.append(name)
                continue
            shutil.copy2(src, dst)
            copied.append(name)
            log(f"[复制] {name} -> {dst}")
        except OSError as exc:
            msg = f"[错误] 复制启动器文件 {name} 失败：{exc}"
            errors.append(msg)
            log(msg)

    # 2. 重写 pyvenv.cfg（UTF-8 无 BOM + CRLF，路径为绝对 Windows 路径）
    version = "3.12"
    match = re.search(r"cpython-(\d+\.\d+(?:\.\d+)?)", real_dir.name)
    if match:
        version = match.group(1)
    home = os.path.normpath(str(real_dir))
    real_exe = os.path.normpath(str(real_dir / "python.exe"))
    venv_path = os.path.normpath(str(venv_root))
    cfg_lines = [
        f"home = {home}",
        "include-system-site-packages = false",
        f"version = {version}",
        f"executable = {real_exe}",
        f"command = {real_exe} -m venv {venv_path}",
    ]
    cfg_text = "\r\n".join(cfg_lines) + "\r\n"
    cfg_path = venv_root / "pyvenv.cfg"
    try:
        old_text = ""
        if cfg_path.is_file():
            old_text = cfg_path.read_bytes().decode("utf-8", errors="replace")
        if old_text != cfg_text:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_bytes(cfg_text.encode("utf-8"))
            log(f"[写入] pyvenv.cfg（home = {home}，version = {version}）")
        else:
            log("[跳过] pyvenv.cfg 已是最新，无需重写")
    except OSError as exc:
        msg = f"[错误] 写入 pyvenv.cfg 失败：{exc}"
        errors.append(msg)
        log(msg)

    if errors:
        log(f"[失败] 启动器固化存在 {len(errors)} 项错误。")
    elif copied:
        log(
            f"[完成] 便携启动器已固化：复制 {len(copied)} 个文件，"
            f"跳过 {len(skipped)} 个已是最新的文件。"
        )
    else:
        log("[完成] 便携启动器与 pyvenv.cfg 均已是最新，无需修改。")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "python_dir": home,
        "venv_python": str(venv_python),
        "copied": copied,
        "skipped": skipped,
    }


# ---------------------------------------------------------------------------
# 步骤：最终校验
# ---------------------------------------------------------------------------

# 在虚拟环境 Python 中执行的导入校验脚本（输出 RESULT_JSON=... 供父进程解析）
_IMPORT_CHECK_CODE = r'''
import json
import sys

MODULES = ("fastapi", "uvicorn", "onnxruntime", "rapidocr", "img2pdf", "yaml", "tokenizers", "httpx")
results = {}
missing = []
for name in MODULES:
    try:
        mod = __import__(name)
        results[name] = str(getattr(mod, "__version__", "ok"))
    except Exception as exc:
        results[name] = "ERR: " + str(exc)
        missing.append(name)
providers = []
try:
    import onnxruntime as ort
    providers = list(ort.get_available_providers())
except Exception:
    pass
print("RESULT_JSON=" + json.dumps({
    "version": sys.version.split()[0],
    "executable": sys.executable,
    "prefix": sys.prefix,
    "modules": results,
    "missing": missing,
    "providers": providers,
}, ensure_ascii=False))
'''


def final_check(
    package_root: Optional[Path] = None,
    log_cb: Optional[LogCallback] = None,
) -> dict:
    """部署后的最终校验：返回 {"ok": bool, "errors": [...], "warnings": [...], "details": {...}}。

    校验内容：
    1. runtime/.venv/Scripts/python.exe 可导入核心运行时依赖，虚拟环境前缀正确，
       onnxruntime.get_available_providers() 包含 CUDAExecutionProvider；
    2. runtime/bin/llama-cpp/llama-server.exe 存在；
    3. 下载清单中的全部模型文件存在且大小 / SHA256 校验通过。
    """
    root = Path(package_root).resolve() if package_root is not None else get_package_root()
    runtime_root = root / "runtime"
    venv_root = runtime_root / ".venv"
    venv_python = venv_root / "Scripts" / "python.exe"

    errors: List[str] = []
    warnings: List[str] = []
    details: Dict[str, Any] = {}

    def log(message: str) -> None:
        _safe_emit(log_cb, message)

    # 1. 虚拟环境 Python 与运行时依赖导入
    if not venv_python.is_file():
        msg = f"[错误] 未找到虚拟环境 Python：{venv_python}"
        errors.append(msg)
        log(msg)
    else:
        log(f"[校验] 检查 Python 运行时与核心依赖导入：{venv_python}")
        env = _build_env(root)
        returncode: Any = "?"
        stdout = ""
        stderr = ""
        try:
            completed = subprocess.run(
                [str(venv_python), "-c", _IMPORT_CHECK_CODE],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                env=env,
                cwd=str(root),
                creationflags=_creation_flags(),
            )
            returncode = completed.returncode
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
        except Exception as exc:
            stderr = str(exc)

        payload: Optional[dict] = None
        for line in stdout.splitlines():
            if line.startswith("RESULT_JSON="):
                try:
                    payload = json.loads(line[len("RESULT_JSON="):])
                except Exception:
                    payload = None

        if payload is None:
            msg = (
                f"[错误] 运行时导入校验未返回结果（退出码 {returncode}）："
                f"{_tail(stderr or stdout, 500)}"
            )
            errors.append(msg)
            log(msg)
        else:
            modules = payload.get("modules") or {}
            missing = list(payload.get("missing") or [])
            providers = list(payload.get("providers") or [])
            details["python"] = {
                "version": payload.get("version"),
                "executable": payload.get("executable"),
                "prefix": payload.get("prefix"),
                "modules": modules,
                "providers": providers,
            }
            log(f"[通过] Python 可执行文件：{payload.get('executable')}（版本 {payload.get('version')}）")

            expected_prefix = os.path.normcase(os.path.normpath(str(venv_root)))
            actual_prefix = os.path.normcase(
                os.path.normpath(str(payload.get("prefix") or ""))
            )
            if actual_prefix != expected_prefix:
                msg = (
                    f"[错误] 虚拟环境前缀不一致：期望 {venv_root}，"
                    f"实际 {payload.get('prefix')}"
                )
                errors.append(msg)
                log(msg)
            else:
                log(f"[通过] 虚拟环境前缀：{payload.get('prefix')}")

            core_missing = [m for m in missing if m not in OPTIONAL_MODULES]
            if core_missing:
                msg = "[错误] 缺少核心运行时依赖：" + "、".join(
                    f"{m}（{modules.get(m, '导入失败')}）" for m in core_missing
                )
                errors.append(msg)
                log(msg)
            else:
                ok_items = [
                    f"{m} {modules.get(m, '')}".strip()
                    for m in IMPORT_MODULES
                    if m not in OPTIONAL_MODULES
                ]
                log("[通过] 核心依赖导入成功：" + "、".join(ok_items))

            optional_missing = [m for m in missing if m in OPTIONAL_MODULES]
            if optional_missing:
                msg = (
                    "[警告] 可选依赖未能导入："
                    + "、".join(optional_missing)
                    + "（不影响主流程，仅测试工具可能不可用）"
                )
                warnings.append(msg)
                log(msg)

            if "CUDAExecutionProvider" in providers:
                log(f"[通过] onnxruntime 执行提供者：{', '.join(providers)}")
            else:
                msg = (
                    "[错误] onnxruntime 未提供 CUDAExecutionProvider"
                    f"（当前可用：{', '.join(providers) or '无'}）。"
                    "请确认已安装 onnxruntime-gpu 与 NVIDIA 显卡驱动。"
                )
                errors.append(msg)
                log(msg)

    # 2. llama.cpp 推理引擎
    server_exe = runtime_root / "bin" / "llama-cpp" / "llama-server.exe"
    if server_exe.is_file():
        dll_count = len(list(server_exe.parent.glob("*.dll")))
        details["llama_server"] = str(server_exe)
        log(f"[通过] llama.cpp 推理引擎存在：{server_exe}（同目录 {dll_count} 个 DLL）")
    else:
        msg = f"[错误] 未找到 llama.cpp 推理引擎：{server_exe}"
        errors.append(msg)
        log(msg)

    # 3. 模型文件大小与 SHA256 校验
    manifest: Optional[dict] = None
    try:
        manifest = downloader.load_manifest()
    except Exception as exc:
        msg = f"[错误] 读取下载清单失败：{exc}"
        errors.append(msg)
        log(msg)
    if manifest is not None:
        models = [e for e in (manifest.get("models") or []) if isinstance(e, dict)]
        passed = 0
        for entry in models:
            target = str(entry.get("target") or "")
            try:
                dest = downloader._safe_join(runtime_root, target)
            except Exception as exc:
                msg = f"[错误] 模型路径不合法：{target}（{exc}）"
                errors.append(msg)
                log(msg)
                continue
            size = entry.get("size")
            sha256 = entry.get("sha256")
            log(f"[校验] 模型文件（{_format_bytes(size)}）：{target} ...")
            if downloader.verify_file(dest, size, sha256):
                passed += 1
                log(f"[通过] {target}")
                continue
            if not dest.is_file():
                reason = "文件不存在"
            elif size is not None and dest.stat().st_size != int(size):
                reason = f"大小不符（期望 {size} 字节，实际 {dest.stat().st_size} 字节）"
            else:
                reason = "SHA256 校验不一致"
            msg = f"[错误] 模型文件校验失败：{target}（{reason}）"
            errors.append(msg)
            log(msg)
        details["models"] = {"total": len(models), "passed": passed}
        log(f"[校验] 模型文件校验完成：{passed}/{len(models)} 通过")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "details": details,
    }


# ---------------------------------------------------------------------------
# 步骤：桌面快捷方式
# ---------------------------------------------------------------------------


def create_desktop_shortcut(
    package_root: Optional[Path] = None,
    log_cb: Optional[LogCallback] = None,
) -> dict:
    """创建桌面快捷方式“干部人事档案智能整档 V2.0”，指向 <安装目录>/开始整理V2.bat。

    通过 PowerShell + WScript.Shell COM 创建；失败仅返回 warning，不阻断部署。
    返回 {"ok": bool, "path": str, "warning": str}。
    """
    root = Path(package_root).resolve() if package_root is not None else get_package_root()

    def log(message: str) -> None:
        _safe_emit(log_cb, message)

    target = root / "开始整理V2.bat"
    result: Dict[str, Any] = {"ok": False, "path": "", "warning": ""}
    if sys.platform != "win32":
        result["warning"] = "当前系统不是 Windows，跳过创建桌面快捷方式"
        log(f"[警告] {result['warning']}")
        return result
    if not target.is_file():
        result["warning"] = f"未找到启动脚本 {target}，跳过创建桌面快捷方式"
        log(f"[警告] {result['warning']}")
        return result

    script = (
        "$ErrorActionPreference = 'Stop'; "
        "try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}; "
        "$desktop = [Environment]::GetFolderPath('Desktop'); "
        "if (-not $desktop) { throw '无法获取桌面目录' }; "
        "$lnk = Join-Path $desktop ($env:SHORTCUT_NAME + '.lnk'); "
        "$ws = New-Object -ComObject WScript.Shell; "
        "$sc = $ws.CreateShortcut($lnk); "
        "$sc.TargetPath = $env:SHORTCUT_TARGET; "
        "$sc.WorkingDirectory = $env:SHORTCUT_WORKDIR; "
        "$sc.Description = $env:SHORTCUT_NAME; "
        "$sc.Save(); "
        "Write-Output $lnk"
    )
    env = os.environ.copy()
    env["SHORTCUT_NAME"] = SHORTCUT_NAME
    env["SHORTCUT_TARGET"] = str(target)
    env["SHORTCUT_WORKDIR"] = str(root)
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=env,
            creationflags=_creation_flags(),
        )
    except Exception as exc:
        result["warning"] = f"创建桌面快捷方式失败：{exc}"
        log(f"[警告] {result['warning']}")
        return result

    if completed.returncode != 0:
        result["warning"] = (
            f"创建桌面快捷方式失败（退出码 {completed.returncode}）："
            f"{_tail(completed.stderr or completed.stdout, 300)}"
        )
        log(f"[警告] {result['warning']}")
        return result

    lines = [l.strip() for l in (completed.stdout or "").splitlines() if l.strip()]
    result["ok"] = True
    result["path"] = lines[-1] if lines else ""
    log(f"[通过] 已创建桌面快捷方式：{result['path'] or SHORTCUT_NAME}")
    return result


def cleanup_temp_files(package_root: Optional[Path] = None) -> dict:
    """清理部署过程中产生的临时下载文件（终止部署或部署完成时自动调用）。

    清理范围：
    - runtime/.cache（含 llama.cpp 下载压缩包、临时依赖清单等）；
    - runtime 下所有残留的 *.part 未完成下载文件；
    - runtime/bin 下残留的 llama_extract_* 临时解压目录；
    - 部署缓存目录：EXE 模式清理 <安装目录>/.cache；源码模式仅清理 .cache/tmp 与 .cache/pip
      （保留开发用的 .cache/build* 等构建产物）。

    返回 {"removed": [...], "failed": [...]}，不抛异常。
    """
    root = Path(package_root).resolve() if package_root is not None else get_package_root()
    runtime_root = root / "runtime"
    removed: List[str] = []
    failed: List[str] = []

    def _remove(path: Path) -> None:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=False)
                removed.append(str(path))
            elif path.exists() or path.is_symlink():
                path.unlink()
                removed.append(str(path))
        except FileNotFoundError:
            pass
        except OSError as exc:
            failed.append(f"{path}（{exc}）")

    _remove(runtime_root / ".cache")

    for base in (runtime_root / "models", runtime_root / "bin"):
        if base.is_dir():
            for part in base.rglob("*.part"):
                _remove(part)

    bin_dir = runtime_root / "bin"
    if bin_dir.is_dir():
        for leftover in bin_dir.glob("llama_extract_*"):
            if leftover.is_dir():
                _remove(leftover)

    cache_root = root / ".cache"
    if is_frozen():
        _remove(cache_root)
    else:
        for name in ("tmp", "pip"):
            _remove(cache_root / name)

    return {"removed": removed, "failed": failed}


# ---------------------------------------------------------------------------
# 完整部署流程
# ---------------------------------------------------------------------------


def run_deploy(
    package_root: Optional[Path] = None,
    progress_cb: Optional[ProgressCallback] = None,
    log_cb: Optional[LogCallback] = None,
    cancel_event: Any = None,
    step_cb: Optional[StepCallback] = None,
    pause_event: Any = None,
) -> dict:
    """执行完整部署流程（全部步骤幂等，可重复运行）。

    参数：
      package_root : 安装目录，默认自动解析（见 get_package_root）
      progress_cb  : progress_cb(总进度百分比 0-100, 当前任务文本)
      log_cb       : log_cb(单行中文日志)
      cancel_event : 取消/终止事件（threading.Event 等带 is_set() 的对象），立即生效
      step_cb      : step_cb(步骤ID, 状态 running/done/failed/skipped, 说明)
      pause_event  : 暂停事件（is_set() 为 True 时暂停下载/挂起子进程，清除后继续）

    返回：
      {"ok": bool, "errors": [...], "warnings": [...], "steps": [...],
       "log_path": str, "package_root": str, "elapsed_seconds": float,
       "cancelled": bool, "cleanup": {...}}
    """
    root = Path(package_root).resolve() if package_root is not None else get_package_root()
    runtime_root = root / "runtime"
    log_path = runtime_root / "deploy.log"
    start_time = time.monotonic()

    session_logs: List[str] = []
    errors: List[str] = []
    warnings: List[str] = []
    steps: List[dict] = []
    current: List[Optional[dict]] = [None]  # 当前执行中的步骤

    # 进度权重映射
    weight_before: Dict[str, float] = {}
    total_weight = 0.0
    for step in STEPS:
        weight_before[step["id"]] = total_weight
        total_weight += float(step["weight"])
    total_weight = total_weight or 100.0
    last_emit = [0.0]

    def log(message: str) -> None:
        text = str(message)
        session_logs.append(f"[{time.strftime('%H:%M:%S')}] {text}")
        _safe_emit(log_cb, text)

    def report(step_id: str, fraction: float, text: str, force: bool = False) -> None:
        if progress_cb is None:
            return
        fraction = max(0.0, min(1.0, float(fraction)))
        step = _STEP_MAP[step_id]
        percent = (
            weight_before[step_id] + float(step["weight"]) * fraction
        ) / total_weight * 100.0
        now = time.monotonic()
        if not force and (now - last_emit[0]) < 0.08:
            return
        last_emit[0] = now
        _safe_emit(progress_cb, round(percent, 2), text)

    def notify_step(step_id: str, status: str, detail: str = "") -> None:
        _safe_emit(step_cb, step_id, status, detail)

    def begin(step_id: str) -> dict:
        step = _STEP_MAP[step_id]
        current[0] = step
        notify_step(step_id, "running", "")
        log(f"[{step['index']}/{len(STEPS)}] {step['title']} ...")
        return step

    def complete(message: str = "") -> None:
        step = current[0]
        if step is None:
            return
        steps.append(
            {
                "id": step["id"],
                "stage": step["stage"],
                "title": step["title"],
                "status": "done",
                "message": message,
            }
        )
        if message:
            log(f"[完成] {step['title']}：{message}")
        report(step["id"], 1.0, f"{step['title']}（完成）", force=True)
        notify_step(step["id"], "done", message)
        current[0] = None

    def mark_failed(message: str) -> None:
        step = current[0]
        errors.append(message)
        if step is None:
            log(f"[错误] {message}")
            return
        log(f"[失败] {step['title']}：{message}")
        steps.append(
            {
                "id": step["id"],
                "stage": step["stage"],
                "title": step["title"],
                "status": "failed",
                "message": message,
                "error": message,
            }
        )
        notify_step(step["id"], "failed", message)
        current[0] = None

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def check_cancel() -> None:
        if _is_cancelled():
            raise _StepFailed("部署已被用户终止")
        while pause_event is not None and pause_event.is_set():
            if _is_cancelled():
                raise _StepFailed("部署已被用户终止")
            time.sleep(0.1)
        if _is_cancelled():
            raise _StepFailed("部署已被用户终止")

    log("=" * 50)
    log("干部人事档案智能整档 V2.0 — 一键部署开始")
    log(f"安装目录：{root}")
    log(f"运行时目录：{runtime_root}")

    aborted = False
    cancelled = False
    cleanup_summary: Dict[str, Any] = {"removed": [], "failed": []}
    try:
        # ---------------- 1. 环境自检 ----------------
        begin("self_check")

        def _self_check_cb(percent: float, message: str) -> None:
            log(message)
            report("self_check", percent / 100.0, message, force=True)

        check_result = self_check(root, progress_cb=_self_check_cb)
        if check_result.get("blocking"):
            raise _StepFailed(
                "环境自检未通过：" + "；".join(check_result["blocking"])
            )
        warnings.extend(check_result.get("warnings") or [])
        complete(f"通过（警告 {len(check_result.get('warnings') or [])} 项）")
        check_cancel()

        # ---------------- 2. 定位 uv ----------------
        begin("locate_uv")
        uv_path = locate_uv(root)
        if uv_path is None:
            if is_frozen():
                raise _StepFailed(
                    f"未找到内嵌的 uv 工具：{get_resource_dir() / 'uv.exe'}，"
                    "部署包可能不完整，请重新解压交付包。"
                )
            raise _StepFailed(
                "未找到 uv 工具。请先安装 uv（https://docs.astral.sh/uv/），"
                "并确认 uv 位于 PATH 或 %USERPROFILE%\\.local\\bin\\uv.exe。"
            )
        log(f"  使用 uv：{uv_path}")
        report("locate_uv", 0.5, "定位 uv 工具", force=True)
        rc, uv_version_out = _run_capture([str(uv_path), "--version"], timeout=20)
        if rc != 0:
            raise _StepFailed(
                f"uv 无法执行（退出码 {rc}）：{_tail(uv_version_out, 300)}"
            )
        uv_version_line = (uv_version_out.strip().splitlines() or ["未知版本"])[0].strip()
        log(f"  uv 版本：{uv_version_line}")
        complete(str(uv_path))
        check_cancel()

        # ---------------- 3. 下载并解压 llama.cpp ----------------
        begin("llama_cpp")
        try:
            manifest = downloader.load_manifest()
        except Exception as exc:
            raise _StepFailed(f"读取下载清单 model_sources.json 失败：{exc}") from exc
        llama_spec = manifest.get("llama_cpp") or {}
        llama_size = int(llama_spec.get("size") or 0)
        log(
            f"  llama.cpp 安装包：{llama_spec.get('target')}"
            f"（{_format_bytes(llama_size)}），优先使用国内镜像下载"
        )

        def llama_progress(downloaded: int, total: int, url: str, dest: Path) -> None:
            if not url:
                # URL 为空表示本地已有且校验通过，直接跳过下载
                report("llama_cpp", 0.8, "llama.cpp 安装包已缓存且校验通过，正在解压", force=True)
                return
            total_bytes = int(total or llama_size or 0)
            fraction = (downloaded / total_bytes) if total_bytes else 0.0
            report(
                "llama_cpp",
                min(fraction, 0.95),
                f"下载 llama.cpp 推理引擎 {fraction * 100:.1f}%"
                f"（{_format_bytes(downloaded)} / {_format_bytes(total_bytes)}）",
            )

        try:
            extract_dir = downloader.ensure_llama_zip(
                runtime_root,
                manifest=manifest,
                progress_cb=llama_progress,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
        except downloader.DownloadCancelled as exc:
            raise _StepFailed(f"部署已被用户终止：{exc}") from exc
        except downloader.DownloadError as exc:
            raise _StepFailed(str(exc)) from exc
        server_exe = Path(extract_dir) / "llama-server.exe"
        if not server_exe.is_file():
            raise _StepFailed(f"llama.cpp 解压后未找到 llama-server.exe：{extract_dir}")
        dll_count = len(list(Path(extract_dir).glob("*.dll")))
        complete(f"已解压到 {extract_dir}（同目录 {dll_count} 个 DLL）")
        check_cancel()

        # ---------------- 4. 安装 Python 环境 ----------------
        begin("python_env")
        env = _build_env(root)
        py_base = runtime_root / ".python"
        venv_root = runtime_root / ".venv"
        venv_python = venv_root / "Scripts" / "python.exe"

        # 4.1 便携 Python 3.12
        real_py = _find_cpython_dir(py_base)
        if real_py is not None:
            log(f"  已存在便携 Python 3.12，跳过安装：{real_py}")
            report("python_env", 0.15, "便携 Python 3.12 已就绪", force=True)
        else:
            log("  正在安装便携 Python 3.12（uv python install）...")
            rc, out = _run_uv(
                uv_path,
                ["python", "install", "3.12", "--install-dir", str(py_base), "--no-bin"],
                env=env,
                log_cb=log,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
            if rc == -2:
                raise _StepFailed("部署已被用户终止")
            if rc != 0:
                raise _StepFailed(f"便携 Python 3.12 安装失败（退出码 {rc}）：{_tail(out)}")
            real_py = _find_cpython_dir(py_base)
            if real_py is None:
                raise _StepFailed(f"安装后仍未找到便携 Python 3.12 目录：{py_base}")
            log(f"  便携 Python 已安装：{real_py}")
            report("python_env", 0.15, "便携 Python 3.12 安装完成", force=True)

        # 4.2 虚拟环境
        if venv_python.is_file():
            log(f"  已存在虚拟环境，直接复用：{venv_root}")
            report("python_env", 0.2, "虚拟环境已就绪（复用）", force=True)
        else:
            log("  正在创建虚拟环境（uv venv）...")
            rc, out = _run_uv(
                uv_path,
                [
                    "venv",
                    "--python",
                    "3.12",
                    "--managed-python",
                    "--seed",
                    str(venv_root),
                ],
                env=env,
                log_cb=log,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
            if rc == -2:
                raise _StepFailed("部署已被用户终止")
            if rc != 0 or not venv_python.is_file():
                raise _StepFailed(f"虚拟环境创建失败（退出码 {rc}）：{_tail(out)}")
            report("python_env", 0.2, "虚拟环境创建完成", force=True)

        # 4.3 安装运行时依赖
        req_src = get_requirements_path(root)
        if req_src is None:
            raise _StepFailed(
                f"未找到依赖清单 requirements.txt（已查找 {get_resource_dir()} 与 {root}）"
            )
        try:
            req_text = req_src.read_text(encoding="utf-8")
        except OSError as exc:
            raise _StepFailed(f"读取依赖清单 {req_src} 失败：{exc}") from exc
        req_cache = runtime_root / ".cache" / "deploy_requirements.txt"
        try:
            req_cache.parent.mkdir(parents=True, exist_ok=True)
            old_req = (
                req_cache.read_text(encoding="utf-8") if req_cache.is_file() else ""
            )
            if old_req != req_text:
                req_cache.write_text(req_text, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise _StepFailed(f"写入临时依赖清单 {req_cache} 失败：{exc}") from exc

        site_packages = venv_root / "Lib" / "site-packages"
        if _requirements_satisfied(site_packages, req_text):
            log("  requirements.txt 中的依赖已全部安装且版本一致，跳过 uv pip install。")
            report("python_env", 0.9, "Python 依赖已安装", force=True)
        else:
            log("  正在按 requirements.txt 安装运行时依赖（首次部署约需数分钟）...")
            rc, out = _run_uv(
                uv_path,
                ["pip", "install", "--python", str(venv_python), "-r", str(req_cache)],
                env=env,
                log_cb=log,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
            if rc == -2:
                raise _StepFailed("部署已被用户终止")
            if rc != 0:
                raise _StepFailed(f"运行时依赖安装失败（退出码 {rc}）：{_tail(out)}")
            report("python_env", 0.9, "Python 依赖安装完成", force=True)

        # 4.4 清洗可能混入的 CPU 版 onnxruntime
        if _has_cpu_onnxruntime(site_packages):
            log("  检测到 CPU 版 onnxruntime，正在卸载并重装 onnxruntime-gpu ...")
            rc, out = _run_uv(
                uv_path,
                ["pip", "uninstall", "--python", str(venv_python), "onnxruntime"],
                env=env,
                log_cb=log,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
            if rc == -2:
                raise _StepFailed("部署已被用户终止")
            if rc != 0:
                raise _StepFailed(f"卸载 CPU 版 onnxruntime 失败（退出码 {rc}）：{_tail(out)}")
            gpu_version = _onnxruntime_gpu_version(req_text)
            rc, out = _run_uv(
                uv_path,
                [
                    "pip",
                    "install",
                    "--python",
                    str(venv_python),
                    "--reinstall",
                    "--no-deps",
                    f"onnxruntime-gpu=={gpu_version}",
                ],
                env=env,
                log_cb=log,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
            if rc == -2:
                raise _StepFailed("部署已被用户终止")
            if rc != 0:
                raise _StepFailed(
                    f"重装 onnxruntime-gpu=={gpu_version} 失败（退出码 {rc}）：{_tail(out)}"
                )
            log(f"  onnxruntime-gpu=={gpu_version} 重装完成。")
        else:
            log("  未检测到 CPU 版 onnxruntime，无需清洗。")
        complete("Python 3.12 与全部运行依赖已就绪")
        check_cancel()

        # ---------------- 5. 下载模型 ----------------
        begin("models")
        model_entries = [
            e for e in (manifest.get("models") or []) if isinstance(e, dict)
        ]
        total_files = len(model_entries)
        total_model_bytes = sum(int(e.get("size") or 0) for e in model_entries)
        file_bytes: Dict[str, int] = {}

        def model_file_cb(index: int, total: int, entry: dict, dest: Path) -> None:
            check_cancel()
            log(
                f"  [{index}/{total}] 准备模型文件：{entry.get('target')}"
                f"（{_format_bytes(entry.get('size'))}）"
            )
            completed_bytes = sum(file_bytes.values())
            if total_model_bytes:
                fraction = completed_bytes / total_model_bytes
            else:
                fraction = (index - 1) / max(total, 1)
            report(
                "models",
                fraction,
                f"下载模型 [{index}/{total}]：{Path(str(entry.get('target') or '')).name}",
                force=True,
            )

        def model_progress(downloaded: int, total: int, url: str, dest: Path) -> None:
            file_bytes[str(dest)] = int(downloaded or 0)
            downloaded_total = sum(file_bytes.values())
            if total_model_bytes:
                fraction = downloaded_total / total_model_bytes
            elif total:
                fraction = (downloaded / total) / max(total_files, 1)
            else:
                fraction = 0.0
            fraction = max(0.0, min(1.0, fraction))
            if total_model_bytes:
                shown_total = min(downloaded_total, total_model_bytes)
                size_text = (
                    f"{_format_bytes(shown_total)} / {_format_bytes(total_model_bytes)}"
                )
            else:
                size_text = _format_bytes(downloaded_total)
            report(
                "models",
                fraction,
                f"下载模型文件 {fraction * 100:.1f}%（{size_text}）",
            )

        try:
            downloader.ensure_models(
                runtime_root,
                manifest=manifest,
                progress_cb=model_progress,
                file_cb=model_file_cb,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
        except downloader.DownloadCancelled as exc:
            raise _StepFailed(f"部署已被用户终止：{exc}") from exc
        except downloader.DownloadError as exc:
            if _is_cancelled():
                raise _StepFailed("部署已被用户终止") from exc
            raise _StepFailed(str(exc)) from exc
        complete(f"共 {total_files} 个模型文件已全部下载并通过校验")
        check_cancel()

        # ---------------- 6. 固化启动器 ----------------
        begin("finalize_launcher")
        report("finalize_launcher", 0.2, "固化便携 Python 启动器", force=True)
        finalize_result = finalize_launcher(root, log_cb=log)
        if not finalize_result.get("ok"):
            raise _StepFailed(
                "；".join(finalize_result.get("errors") or ["便携启动器固化失败"])
            )
        pyvenv_ref = runtime_root / ".venv" / "pyvenv.cfg"
        complete(f"home = {finalize_result.get('python_dir')}（{pyvenv_ref.name} 已重写）")
        check_cancel()

        # ---------------- 7. 最终校验 ----------------
        begin("final_check")
        report("final_check", 0.1, "校验运行时依赖、CUDA 与模型完整性", force=True)
        check_result = final_check(root, log_cb=log)
        warnings.extend(check_result.get("warnings") or [])
        if not check_result.get("ok"):
            errors_detail = check_result.get("errors") or ["最终校验失败"]
            raise _StepFailed("；".join(errors_detail[:5]))
        complete(
            "运行时导入、CUDAExecutionProvider、llama-server.exe 与全部模型文件校验通过"
        )
        check_cancel()

        # ---------------- 8. 桌面快捷方式 ----------------
        begin("shortcut")
        report("shortcut", 0.4, "创建桌面快捷方式", force=True)
        shortcut_result = create_desktop_shortcut(root, log_cb=log)
        if shortcut_result.get("ok"):
            complete(f"快捷方式：{shortcut_result.get('path') or SHORTCUT_NAME}")
        else:
            warning_text = shortcut_result.get("warning") or "创建桌面快捷方式失败"
            warnings.append(warning_text)
            log(f"[警告] {warning_text}（不影响部署，继续收尾）")
            complete(f"未创建桌面快捷方式（{warning_text}），不影响使用")

        # 部署成功后自动清理临时下载文件（.part、llama.cpp 压缩包、临时缓存等）
        cleanup_summary = cleanup_temp_files(root)
        if cleanup_summary.get("removed"):
            log(f"  已自动清理临时下载文件：{len(cleanup_summary['removed'])} 项")
        for item in cleanup_summary.get("failed") or []:
            log(f"[警告] 清理临时文件失败：{item}")

    except _StepFailed as exc:
        aborted = True
        cancelled = _is_cancelled()
        if cancelled:
            terminate_active_processes()
            cleanup_summary = cleanup_temp_files(root)
            log("  已停止后台进程并自动清理临时下载文件。")
            for item in cleanup_summary.get("failed") or []:
                log(f"[警告] 清理临时文件失败：{item}")
            mark_failed("部署已被用户终止（已清理临时下载文件）")
        else:
            mark_failed(str(exc))
    except Exception as exc:  # 兜底未知异常，保证日志与结果结构完整
        aborted = True
        if _is_cancelled():
            cancelled = True
            terminate_active_processes()
            cleanup_summary = cleanup_temp_files(root)
            log("[错误] 部署已被用户终止，已停止后台进程并自动清理临时下载文件。")
            for item in cleanup_summary.get("failed") or []:
                log(f"[警告] 清理临时文件失败：{item}")
            mark_failed("部署已被用户终止（已清理临时下载文件）")
        else:
            log("[错误] 部署过程中发生未预期异常：")
            log(traceback.format_exc())
            mark_failed(f"部署过程中发生未预期异常：{exc}")

    # 补齐未执行步骤（标记为 skipped，便于界面展示）
    executed_ids = {s["id"] for s in steps}
    for step in STEPS:
        if step["id"] in executed_ids or step["id"] == "write_log":
            continue
        steps.append(
            {
                "id": step["id"],
                "stage": step["stage"],
                "title": step["title"],
                "status": "skipped",
                "message": "未执行（前序步骤未通过）" if aborted else "未执行",
            }
        )

    # ---------------- 9. 写部署日志 ----------------
    log_step = _STEP_MAP["write_log"]
    notify_step("write_log", "running", "")
    log(f"[{log_step['index']}/{len(STEPS)}] {log_step['title']} ...")
    report("write_log", 0.5, "保存部署日志", force=True)

    ok_before_log = (not errors) and all(s["status"] == "done" for s in steps)
    elapsed = time.monotonic() - start_time
    session_lines: List[str] = [
        "=" * 60,
        f"部署会话：{time.strftime('%Y-%m-%d %H:%M:%S')} "
        f"（{'成功' if ok_before_log else '未成功'}，用时 {elapsed:.1f} 秒）",
        f"安装目录：{root}",
        f"运行模式：{'EXE（已打包）' if is_frozen() else '源码'}",
        "-" * 60,
    ]
    session_lines.extend(session_logs)
    if errors:
        session_lines.append("-" * 60)
        session_lines.append("错误汇总：")
        for item in errors:
            session_lines.append(f"  - {item}")
    if warnings:
        session_lines.append("-" * 60)
        session_lines.append("警告汇总：")
        for item in warnings:
            session_lines.append(f"  - {item}")
    session_lines.append("=" * 60)

    write_ok = True
    write_error = ""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(session_lines) + "\n")
    except OSError as exc:
        write_ok = False
        write_error = f"写入部署日志 {log_path} 失败：{exc}"

    if write_ok:
        steps.append(
            {
                "id": "write_log",
                "stage": log_step["stage"],
                "title": log_step["title"],
                "status": "done",
                "message": str(log_path),
            }
        )
        log(f"[完成] {log_step['title']}：{log_path}")
        report("write_log", 1.0, "部署日志已保存", force=True)
        notify_step("write_log", "done", str(log_path))
    else:
        errors.append(write_error)
        steps.append(
            {
                "id": "write_log",
                "stage": log_step["stage"],
                "title": log_step["title"],
                "status": "failed",
                "message": write_error,
                "error": write_error,
            }
        )
        log(f"[失败] {log_step['title']}：{write_error}")
        notify_step("write_log", "failed", write_error)

    steps.sort(key=lambda s: _STEP_MAP.get(s["id"], {}).get("index", 99))
    ok = (not errors) and all(s["status"] == "done" for s in steps)
    if ok:
        log("全部部署步骤已完成，环境已就绪，可点击“启动软件”或双击“开始整理V2.bat”。")
    else:
        log(
            f"部署未完成：共 {len(errors)} 项错误，{len(warnings)} 项警告；"
            f"详情请查看日志：{log_path}"
        )

    return {
        "ok": ok,
        "errors": errors,
        "warnings": warnings,
        "steps": steps,
        "log_path": str(log_path),
        "package_root": str(root),
        "elapsed_seconds": round(elapsed, 1),
        "cancelled": bool(cancelled),
        "cleanup": cleanup_summary,
    }


# ---------------------------------------------------------------------------
# 命令行体检（--check-only）
# ---------------------------------------------------------------------------


def check_only(package_root: Optional[Path] = None) -> int:
    """仅执行环境自检与部署资源检查：不下载、不修改系统。

    打印中文可读结果与一行 RESULT_JSON 摘要；全部无阻断项返回 0，否则返回 1。
    """
    # 打包为无控制台 EXE 时 print 可能没有 stdout，尽量附着父控制台避免异常
    if sys.stdout is None:
        try:
            import ctypes

            ctypes.windll.kernel32.AttachConsole(-1)
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
            sys.stderr = sys.stdout
        except Exception:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")

    root = Path(package_root).resolve() if package_root is not None else get_package_root()
    blocking: List[str] = []
    warnings: List[str] = []

    print("=" * 64)
    print("  干部人事档案智能整档 V2.0 — 部署环境体检（--check-only）")
    print("=" * 64)
    print(f"  运行模式  : {'EXE（已打包）' if is_frozen() else '源码'}")
    print(f"  安装目录  : {root}")
    print(f"  资源目录  : {get_resource_dir()}")
    print(f"  运行时目录: {root / 'runtime'}")
    print("")

    print("[1/2] 运行环境自检")

    def _print_cb(percent: float, message: str) -> None:
        print(f"  {message}", flush=True)

    check_result = self_check(root, progress_cb=_print_cb)
    blocking.extend(check_result.get("blocking") or [])
    warnings.extend(check_result.get("warnings") or [])
    print("")

    print("[2/2] 部署资源自检")

    # 下载清单
    try:
        manifest = downloader.load_manifest()
        models = [e for e in (manifest.get("models") or []) if isinstance(e, dict)]
        llama_spec = manifest.get("llama_cpp") or {}
        models_bytes = sum(int(e.get("size") or 0) for e in models)
        llama_bytes = int(llama_spec.get("size") or 0) if isinstance(llama_spec, dict) else 0
        print(
            f"  [通过] 下载清单可加载：模型 {len(models)} 个（{_format_bytes(models_bytes)}），"
            f"llama.cpp 安装包 {_format_bytes(llama_bytes)}"
        )
        print(f"         清单文件：{_find_manifest_path() or '（内嵌/未知路径）'}")
    except Exception as exc:
        msg = f"[阻断] 下载清单 model_sources.json 无法加载：{exc}"
        blocking.append(msg)
        print(f"  {msg}")

    # requirements.txt
    req_path = get_requirements_path(root)
    if req_path is None:
        msg = (
            f"[阻断] 未找到依赖清单 requirements.txt（已查找 {get_resource_dir()} 与 {root}）"
        )
        blocking.append(msg)
        print(f"  {msg}")
    else:
        try:
            req_text = req_path.read_text(encoding="utf-8")
            deps = [
                line.strip()
                for line in req_text.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            print(f"  [通过] 依赖清单可读取：{req_path}（{len(deps)} 项依赖）")
        except OSError as exc:
            msg = f"[阻断] 依赖清单 requirements.txt 无法读取：{exc}"
            blocking.append(msg)
            print(f"  {msg}")

    # uv 工具
    uv_path = locate_uv(root)
    if uv_path is None:
        if is_frozen():
            msg = (
                f"[阻断] 未找到内嵌的 uv 工具：{get_resource_dir() / 'uv.exe'}"
                "（部署包不完整，请重新解压交付包）"
            )
        else:
            msg = (
                "[阻断] 未找到 uv 工具（请安装 uv 并确认位于 PATH 或 "
                "%USERPROFILE%\\.local\\bin\\uv.exe）"
            )
        blocking.append(msg)
        print(f"  {msg}")
    else:
        rc, out = _run_capture([str(uv_path), "--version"], timeout=20)
        version_line = (out.strip().splitlines() or [""])[0].strip()
        if rc == 0:
            print(f"  [通过] uv 已就绪：{uv_path}（{version_line}）")
        else:
            msg = f"[阻断] uv 无法执行（退出码 {rc}）：{_tail(out, 200)}"
            blocking.append(msg)
            print(f"  {msg}")

    print("")
    print("-" * 64)
    if blocking:
        print(f"阻断项（{len(blocking)} 项，必须解决后才能部署）：")
        for item in blocking:
            print(f"  {item}")
    if warnings:
        print(f"警告项（{len(warnings)} 项，不阻断部署）：")
        for item in warnings:
            print(f"  {item}")
    conclusion = "通过（无阻断项）" if not blocking else f"未通过（{len(blocking)} 项阻断）"
    print(f"自检结论：{conclusion}")
    print("-" * 64)

    summary = {
        "ok": not blocking,
        "frozen": is_frozen(),
        "package_root": str(root),
        "resource_dir": str(get_resource_dir()),
        "blocking": blocking,
        "warnings": warnings,
        "info": check_result.get("info") or {},
    }
    print("RESULT_JSON=" + json.dumps(summary, ensure_ascii=False))
    return 0 if not blocking else 1
