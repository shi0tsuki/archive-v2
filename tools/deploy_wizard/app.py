#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""干部人事档案智能整档 V2.0 — 一键部署与环境体检（tkinter GUI + 命令行入口）。

用法：
    python app.py                 启动图形界面（一键部署向导）
    python app.py --check-only    仅执行环境自检与资源检查并输出结果（退出码 0 通过 / 1 存在阻断项）
    python app.py --version       显示版本号

说明：本文件既可作为 PyInstaller 打包入口（frozen），也可直接用系统 Python 或
runtime\\.venv\\Scripts\\python.exe 运行；源码模式下不导入任何 app/ 业务包，
部署逻辑全部位于同目录 core.py，下载逻辑位于同目录 downloader.py。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 直接以脚本方式运行时，确保同目录的 core / downloader 可被导入
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:  # 作为包导入（deploy_wizard.app / tools.deploy_wizard.app）
    from . import core
except ImportError:  # 直接运行 app.py
    import core  # type: ignore

import tkinter as tk  # noqa: E402
from tkinter import messagebox, scrolledtext, ttk  # noqa: E402

APP_TITLE = "干部人事档案智能整档 V2.0 — 一键部署与环境体检"
BG_COLOR = "#F5F7FA"
CARD_BG = "#FFFFFF"
BORDER_COLOR = "#DCE3EC"
FONT_FAMILY = "Microsoft YaHei UI"

# 基础窗口尺寸（逻辑像素，高 DPI 时按缩放比例放大）；宽高比约 820×560
BASE_WIDTH = 820
BASE_HEIGHT = 560

# 4 个阶段卡片（与 core.STEPS 中的 stage 编号对应）
STAGES: Tuple[Tuple[int, str], ...] = (
    (1, "① 环境自检"),
    (2, "② 下载推理引擎与模型"),
    (3, "③ 安装运行环境"),
    (4, "④ 部署校验与收尾"),
)

# 阶段状态：文字符号 + 文案 + 颜色（使用常见几何符号，避免依赖 emoji 字体）
STAGE_VISUAL: Dict[str, Tuple[str, str, str]] = {
    "pending": ("○", "待执行", "#7A869A"),
    "partial": ("◐", "待继续", "#9A6700"),
    "running": ("▶", "进行中", "#1F6FEB"),
    "done": ("✓", "完成", "#1A7F37"),
    "failed": ("✗", "失败", "#C62828"),
}


def _enable_dpi_awareness() -> None:
    """开启 Windows 高 DPI 感知，避免界面模糊（失败时忽略）。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _strip_tag(message: str) -> str:
    """去掉日志前缀标签（如 [通过]），用于状态栏简洁展示。"""
    text = str(message).strip()
    if text.startswith("[") and "]" in text:
        return text.split("]", 1)[1].strip()
    return text


class DeployWizardApp:
    """一键部署向导主窗口。"""

    def __init__(self, root: tk.Tk, package_root: Path) -> None:
        self.root = root
        self.package_root = Path(package_root)
        self.runtime_root = self.package_root / "runtime"

        # 后台线程 → 界面线程的事件队列
        self.events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.worker: Optional[threading.Thread] = None
        self.busy = False            # 正在执行部署或环境检测
        self.deploying = False       # 正在执行部署
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()
        self._terminating = False    # 已点击“终止部署”，等待后台线程收尾

        # 进度条平滑动画
        self._progress_current = 0.0
        self._progress_target = 0.0

        # 各部署步骤状态（步骤ID → running/done/failed/skipped）
        self._step_status: Dict[str, str] = {}
        self._check_blocked = False
        self._launch_available = False

        self.stage_widgets: Dict[int, Dict[str, tk.Label]] = {}
        self._build_ui()
        self._refresh_launch_state()
        self._reset_cards()
        self._update_buttons()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(60, self._poll_events)
        self.root.after(40, self._animate_progress)
        # 启动后自动执行一次环境体检，填充阶段 ① 状态与日志
        self.root.after(250, self._on_recheck)

    # ------------------------------------------------------------------
    # 界面构建
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.root.title(APP_TITLE)
        self.root.configure(bg=BG_COLOR)
        self._center_window()

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Wizard.Horizontal.TProgressbar",
            troughcolor="#E3E8EF",
            background="#1F6FEB",
            bordercolor="#E3E8EF",
            lightcolor="#1F6FEB",
            darkcolor="#1F6FEB",
            thickness=10,
        )
        style.configure(
            "Primary.TButton",
            font=(FONT_FAMILY, 10, "bold"),
            padding=(16, 7),
            background="#1F6FEB",
            foreground="#FFFFFF",
            borderwidth=0,
            focuscolor="#1F6FEB",
        )
        style.map(
            "Primary.TButton",
            background=[("disabled", "#A9C4F5"), ("active", "#1558C0")],
            foreground=[("disabled", "#F0F4FA")],
        )
        style.configure(
            "Secondary.TButton",
            font=(FONT_FAMILY, 10),
            padding=(12, 7),
        )
        style.configure(
            "Danger.TButton",
            font=(FONT_FAMILY, 10),
            padding=(12, 7),
            foreground="#C62828",
        )
        style.map(
            "Danger.TButton",
            foreground=[("disabled", "#B0BEC5"), ("active", "#9B1C1C")],
        )

        main = tk.Frame(self.root, bg=BG_COLOR)
        main.pack(fill="both", expand=True, padx=20, pady=14)

        # 顶部：产品标题 + 说明
        header = tk.Frame(main, bg=BG_COLOR)
        header.pack(fill="x")
        tk.Label(
            header,
            text="干部人事档案智能整档 V2.0",
            font=(FONT_FAMILY, 17, "bold"),
            bg=BG_COLOR,
            fg="#1F2933",
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            header,
            text=(
                "一键部署与环境体检：先检测显卡 / 磁盘 / 网络，再自动下载推理引擎（约 390 MB）"
                "与模型（约 3.8 GB，国内镜像免代理），安装运行环境并完成校验。"
            ),
            font=(FONT_FAMILY, 9),
            bg=BG_COLOR,
            fg="#52606D",
            justify="left",
            anchor="w",
            wraplength=760,
        ).pack(fill="x", pady=(4, 0))

        # 阶段卡片
        card = tk.Frame(
            main,
            bg=CARD_BG,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        card.pack(fill="x", pady=(10, 8))
        for stage_id, stage_title in STAGES:
            row = tk.Frame(card, bg=CARD_BG)
            row.pack(fill="x", padx=14, pady=5)
            symbol = tk.Label(
                row,
                text="○",
                width=2,
                font=(FONT_FAMILY, 12, "bold"),
                bg=CARD_BG,
                fg="#7A869A",
            )
            symbol.pack(side="left")
            tk.Label(
                row,
                text=stage_title,
                font=(FONT_FAMILY, 10, "bold"),
                bg=CARD_BG,
                fg="#323F4B",
            ).pack(side="left", padx=(6, 0))
            status = tk.Label(
                row,
                text="○ 待执行",
                font=(FONT_FAMILY, 10),
                bg=CARD_BG,
                fg="#7A869A",
            )
            status.pack(side="right")
            self.stage_widgets[stage_id] = {"symbol": symbol, "status": status}

        # 进度条 + 当前任务
        progress_frame = tk.Frame(main, bg=BG_COLOR)
        progress_frame.pack(fill="x", pady=(2, 4))
        self.progress = ttk.Progressbar(
            progress_frame,
            style="Wizard.Horizontal.TProgressbar",
            mode="determinate",
            maximum=100.0,
            value=0.0,
        )
        self.progress.pack(fill="x")
        self.task_var = tk.StringVar(value="当前任务：等待开始")
        tk.Label(
            progress_frame,
            textvariable=self.task_var,
            font=(FONT_FAMILY, 9),
            bg=BG_COLOR,
            fg="#334E68",
            anchor="w",
        ).pack(fill="x", pady=(5, 0))

        # 日志区（只读、自动滚动）
        log_frame = tk.Frame(main, bg=BG_COLOR)
        log_frame.pack(fill="both", expand=True, pady=(4, 0))
        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            height=9,
            state="disabled",
            wrap="word",
            font=(FONT_FAMILY, 9),
            bg="#FFFFFF",
            fg="#243B53",
            relief="flat",
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=8,
            pady=6,
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_configure("info", foreground="#243B53")
        self.log_text.tag_configure("ok", foreground="#1A7F37")
        self.log_text.tag_configure("warn", foreground="#9A6700")
        self.log_text.tag_configure("error", foreground="#C62828")

        # 底部按钮
        button_frame = tk.Frame(main, bg=BG_COLOR)
        button_frame.pack(fill="x", pady=(10, 0))
        self.btn_start = ttk.Button(
            button_frame,
            text="开始部署",
            style="Primary.TButton",
            command=self._on_start,
        )
        self.btn_start.pack(side="left")
        self.btn_pause = ttk.Button(
            button_frame,
            text="暂停部署",
            style="Secondary.TButton",
            command=self._on_pause,
            state="disabled",
        )
        self.btn_pause.pack(side="left", padx=(8, 0))
        self.btn_terminate = ttk.Button(
            button_frame,
            text="终止部署",
            style="Danger.TButton",
            command=self._on_terminate,
            state="disabled",
        )
        self.btn_terminate.pack(side="left", padx=(8, 0))
        self.btn_recheck = ttk.Button(
            button_frame,
            text="重新检测",
            style="Secondary.TButton",
            command=self._on_recheck,
        )
        self.btn_recheck.pack(side="left", padx=(8, 0))
        self.btn_open = ttk.Button(
            button_frame,
            text="打开安装目录",
            style="Secondary.TButton",
            command=self._on_open_dir,
        )
        self.btn_open.pack(side="left", padx=(8, 0))
        self.btn_launch = ttk.Button(
            button_frame,
            text="启动软件",
            style="Secondary.TButton",
            command=self._on_launch,
            state="disabled",
        )
        self.btn_launch.pack(side="right")

    def _center_window(self) -> None:
        """按 DPI 缩放设置窗口尺寸并居中显示。"""
        self.root.update_idletasks()
        try:
            scale = max(1.0, float(self.root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            scale = 1.0
        width = int(BASE_WIDTH * scale)
        height = int(BASE_HEIGHT * scale)
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - int(20 * scale))
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(int(760 * scale), int(520 * scale))

    # ------------------------------------------------------------------
    # 状态刷新
    # ------------------------------------------------------------------

    def _reset_cards(self) -> None:
        self._step_status.clear()
        self._refresh_stage_cards()

    def _refresh_stage_cards(self) -> None:
        """根据各步骤状态重新计算 4 个阶段卡片的状态。"""
        for stage_id, _title in STAGES:
            step_ids = [s["id"] for s in core.STEPS if s["stage"] == stage_id]
            statuses = [self._step_status.get(step_id) for step_id in step_ids]
            done_count = sum(1 for st in statuses if st == "done")
            if any(st == "failed" for st in statuses):
                key = "failed"
            elif statuses and all(st == "done" for st in statuses):
                key = "done"
            elif any(st == "running" for st in statuses):
                key = "running"
            elif any(st == "done" for st in statuses):
                key = "partial"
            else:
                key = "pending"
            symbol, text, color = STAGE_VISUAL[key]
            if key == "partial":
                text = f"待继续（{done_count}/{len(step_ids)}）"
            widgets = self.stage_widgets.get(stage_id)
            if widgets:
                widgets["symbol"].configure(text=symbol, fg=color)
                widgets["status"].configure(text=text, fg=color)

    def _refresh_launch_state(self) -> None:
        """运行环境与启动脚本均已存在时，才允许点击“启动软件”。"""
        venv_python = self.runtime_root / ".venv" / "Scripts" / "python.exe"
        launcher = self.package_root / "开始整理V2.bat"
        self._launch_available = venv_python.is_file() and launcher.is_file()

    def _update_buttons(self) -> None:
        start_blocked = self.busy or self._check_blocked
        self.btn_start.configure(state="disabled" if start_blocked else "normal")
        self.btn_recheck.configure(state="disabled" if self.busy else "normal")
        self.btn_open.configure(state="normal")
        deploy_active = self.deploying and self.busy and not self._terminating
        self.btn_pause.configure(
            state="normal" if deploy_active else "disabled",
            text="继续部署" if self.pause_event.is_set() else "暂停部署",
        )
        self.btn_terminate.configure(state="normal" if deploy_active else "disabled")
        launch_enabled = self._launch_available and not self.busy
        self.btn_launch.configure(state="normal" if launch_enabled else "disabled")

    # ------------------------------------------------------------------
    # 后台任务与事件循环
    # ------------------------------------------------------------------

    def _post(self, kind: str, payload: Any = None) -> None:
        self.events.put((kind, payload))

    def _launch_worker(self, target) -> None:
        self.worker = threading.Thread(target=target, name="deploy-worker", daemon=True)
        self.worker.start()

    def _poll_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                self._handle_event(kind, payload)
        except queue.Empty:
            pass
        self.root.after(60, self._poll_events)

    def _handle_event(self, kind: str, payload: Any) -> None:
        if kind == "log":
            self._append_log(str(payload))
        elif kind == "task":
            self.task_var.set(f"当前任务：{payload}")
        elif kind == "progress":
            percent, text = payload
            self._progress_target = max(0.0, min(100.0, float(percent)))
            if text:
                self.task_var.set(f"当前任务：{text}")
        elif kind == "step":
            step_id, status, _detail = payload
            self._step_status[step_id] = status
            self._refresh_stage_cards()
        elif kind == "recheck_done":
            self._on_recheck_done(payload)
        elif kind == "deploy_done":
            self._on_deploy_done(payload)

    def _animate_progress(self) -> None:
        """进度条平滑逼近目标值，避免下载时数值跳动。"""
        if self._progress_current < self._progress_target:
            delta = self._progress_target - self._progress_current
            self._progress_current = min(
                self._progress_target, self._progress_current + max(0.35, delta * 0.18)
            )
        elif self._progress_current > self._progress_target:
            self._progress_current = self._progress_target
        try:
            self.progress["value"] = self._progress_current
        except tk.TclError:
            return
        self.root.after(40, self._animate_progress)

    def _append_log(self, message: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {message}"
        tag = "info"
        if any(key in message for key in ("[错误]", "[失败]", "[阻断]", "[异常]")):
            tag = "error"
        elif "[警告]" in message:
            tag = "warn"
        elif any(key in message for key in ("[通过]", "[完成]", "[复制]", "[写入]")):
            tag = "ok"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n", tag)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------------
    # 按钮：开始部署
    # ------------------------------------------------------------------

    def _on_start(self) -> None:
        if self.busy:
            return
        self.busy = True
        self.deploying = True
        self._terminating = False
        self.cancel_event.clear()
        self.pause_event.clear()
        self._check_blocked = False
        self._reset_cards()
        self._progress_current = 0.0
        self._progress_target = 0.0
        self.progress["value"] = 0.0
        self.task_var.set("当前任务：准备开始部署...")
        self._append_log("=" * 46)
        self._append_log(
            "开始一键部署：依次执行环境自检 → 下载推理引擎 → 安装运行环境 → "
            "下载模型 → 固化启动器 → 部署校验 → 创建快捷方式。"
        )
        self._update_buttons()
        self._launch_worker(self._deploy_worker)

    def _deploy_worker(self) -> None:
        try:
            result = core.run_deploy(
                self.package_root,
                progress_cb=lambda percent, text: self._post(
                    "progress", (percent, text)
                ),
                log_cb=lambda message: self._post("log", message),
                cancel_event=self.cancel_event,
                step_cb=lambda step_id, status, detail: self._post(
                    "step", (step_id, status, detail)
                ),
                pause_event=self.pause_event,
            )
        except Exception:
            self._post("log", "[错误] 部署线程异常：\n" + traceback.format_exc())
            result = {
                "ok": False,
                "errors": ["部署线程异常，请查看日志与 runtime\\deploy.log"],
                "warnings": [],
                "steps": [],
            }
        self._post("deploy_done", result)

    def _on_deploy_done(self, result: dict) -> None:
        self.busy = False
        self.deploying = False
        self._terminating = False
        self.pause_event.clear()
        ok = bool(result.get("ok"))
        cancelled = bool(result.get("cancelled"))
        errors: List[str] = list(result.get("errors") or [])
        steps: List[dict] = list(result.get("steps") or [])
        for step in steps:
            step_id = step.get("id")
            if step_id:
                self._step_status[step_id] = step.get("status") or "skipped"
        self._refresh_stage_cards()
        self._refresh_launch_state()

        if ok:
            self._progress_target = 100.0
            self.task_var.set("当前任务：部署完成，环境已就绪")
            self._launch_available = True
        elif cancelled:
            self.task_var.set("当前任务：部署已终止，临时下载文件已清理")
        else:
            self.task_var.set("当前任务：部署未完成，请查看日志后重试")
        self._update_buttons()

        log_path = result.get("log_path") or str(self.runtime_root / "deploy.log")
        if ok:
            elapsed = result.get("elapsed_seconds")
            elapsed_text = f"（用时 {elapsed} 秒）" if elapsed is not None else ""
            messagebox.showinfo(
                "部署完成",
                "一键部署已完成，运行环境已就绪！" + elapsed_text + "\n\n"
                f"安装目录：{self.package_root}\n"
                f"部署日志：{log_path}\n\n"
                "临时下载文件已自动清理。\n"
                "点击“启动软件”或双击“开始整理V2.bat”即可开始使用。",
                parent=self.root,
            )
        elif cancelled:
            self._append_log("[终止] 部署已终止，临时下载文件已自动清理。")
            messagebox.showinfo(
                "部署已终止",
                "部署已终止，后台下载进程已停止，临时下载文件已自动清理。\n\n"
                "如需重新部署，请点击“开始部署”。",
                parent=self.root,
            )
        else:
            shown = errors[:5]
            detail = "\n".join(shown) if shown else "未知错误"
            if len(errors) > 5:
                detail += f"\n……共 {len(errors)} 项错误"
            messagebox.showerror(
                "部署未完成",
                f"部署过程中出现 {len(errors)} 项错误：\n\n{detail}\n\n"
                f"请查看部署日志：{log_path}\n"
                "解决后可点击“开始部署”重试（已完成的步骤会自动跳过）。",
                parent=self.root,
            )

    # ------------------------------------------------------------------
    # 按钮：暂停/继续部署、终止部署
    # ------------------------------------------------------------------

    def _on_pause(self) -> None:
        if not (self.busy and self.deploying) or self._terminating:
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self._append_log("[继续] 已恢复部署，继续下载与安装...")
            self.task_var.set("当前任务：已恢复部署...")
        else:
            self.pause_event.set()
            self._append_log("[暂停] 部署已暂停；可点击“继续部署”恢复，或点击“终止部署”退出。")
            self.task_var.set("当前任务：部署已暂停（可继续或终止）")
        self._update_buttons()

    def _on_terminate(self) -> None:
        if not (self.busy and self.deploying) or self._terminating:
            return
        if not messagebox.askyesno(
            "确认终止部署",
            "终止后将立即停止后台下载/安装进程，并清理已下载的临时文件。\n确定要终止部署吗？",
            parent=self.root,
        ):
            return
        self._terminating = True
        self.pause_event.clear()
        self.cancel_event.set()
        # 立即强制结束 uv.exe 等子进程树，避免后台继续下载
        try:
            core.terminate_active_processes()
        except Exception:
            pass
        self._append_log("[终止] 正在终止部署并清理临时下载文件，请稍候...")
        self.task_var.set("当前任务：正在终止部署并清理临时文件...")
        self._update_buttons()

    # ------------------------------------------------------------------
    # 按钮：重新检测
    # ------------------------------------------------------------------

    def _on_recheck(self) -> None:
        if self.busy:
            return
        self.busy = True
        self.deploying = False
        self._terminating = False
        self.cancel_event.clear()
        self.pause_event.clear()
        self._reset_cards()
        self.task_var.set("当前任务：正在执行环境自检...")
        self._append_log("=" * 46)
        self._append_log("开始环境体检（重新检测）：检查系统、显卡、磁盘空间、网络与部署资源...")
        self._update_buttons()
        self._launch_worker(self._recheck_worker)

    def _recheck_worker(self) -> None:
        def _cb(percent: float, message: str) -> None:
            self._post("log", message)
            self._post("task", "环境自检：" + _strip_tag(message))

        try:
            result = core.self_check(self.package_root, progress_cb=_cb)
        except Exception:
            self._post("log", "[错误] 环境自检异常：\n" + traceback.format_exc())
            result = {
                "blocking": ["环境自检异常，请查看日志"],
                "warnings": [],
                "info": {},
            }
        self._post("recheck_done", result)

    def _on_recheck_done(self, result: dict) -> None:
        self.busy = False
        blocking: List[str] = list(result.get("blocking") or [])
        warnings: List[str] = list(result.get("warnings") or [])
        self._step_status["self_check"] = "failed" if blocking else "done"
        if not blocking:
            # 顺带确认 uv 工具是否就绪，让阶段 ① 完整显示为“完成”
            if core.locate_uv(self.package_root) is not None:
                self._step_status["locate_uv"] = "done"
            else:
                self._append_log(
                    "[警告] 未找到 uv 工具，开始部署前请确认部署包完整或系统已安装 uv。"
                )
        self._refresh_stage_cards()
        self._check_blocked = bool(blocking)
        self._refresh_launch_state()
        self._update_buttons()

        self._append_log(
            f"环境体检完成：阻断项 {len(blocking)} 个，警告项 {len(warnings)} 项。"
        )
        if blocking:
            self._append_log("[阻断] 存在阻断项，暂时无法开始部署，请先处理以下问题：")
            for item in blocking:
                self._append_log(f"  {item}")
            self.task_var.set("当前任务：存在阻断项，请处理后再点击“重新检测”")
        else:
            self.task_var.set("当前任务：环境体检通过，可以点击“开始部署”")
            if warnings:
                for item in warnings:
                    self._append_log(f"  {item}")

    # ------------------------------------------------------------------
    # 按钮：打开安装目录 / 启动软件
    # ------------------------------------------------------------------

    def _on_open_dir(self) -> None:
        try:
            if not self.package_root.is_dir():
                messagebox.showwarning(
                    "目录不存在",
                    f"安装目录不存在：{self.package_root}",
                    parent=self.root,
                )
                return
            os.startfile(str(self.package_root))  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开安装目录：{exc}", parent=self.root)

    def _on_launch(self) -> None:
        launcher = self.package_root / "开始整理V2.bat"
        if not launcher.is_file():
            messagebox.showwarning(
                "未找到启动脚本",
                f"未找到启动脚本：{launcher}\n请先完成一键部署，或确认交付包文件完整。",
                parent=self.root,
            )
            return
        try:
            os.startfile(str(launcher))  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showerror("启动失败", f"无法启动软件：{exc}", parent=self.root)

    # ------------------------------------------------------------------
    # 关闭窗口
    # ------------------------------------------------------------------

    def _on_close(self) -> None:
        if self.busy:
            if not messagebox.askyesno(
                "确认退出",
                "部署任务正在运行，关闭窗口将终止部署、停止后台下载进程并清理临时下载文件。\n确定要退出吗？",
                parent=self.root,
            ):
                return
            # 1) 通知后台线程终止并立即结束所有子进程树（uv.exe 等）
            self._terminating = True
            self.pause_event.clear()
            self.cancel_event.set()
            try:
                core.terminate_active_processes()
            except Exception:
                pass
            # 2) 等待后台线程完成清理（最多 5 秒），避免下载线程与子进程继续运行
            worker = self.worker
            if worker is not None and worker.is_alive():
                worker.join(timeout=5)
            # 3) 再次兜底结束子进程，并同步清理临时下载文件（幂等）
            try:
                core.terminate_active_processes()
                core.cleanup_temp_files(self.package_root)
            except Exception:
                pass
        self.root.destroy()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def run_gui() -> int:
    """启动图形界面。"""
    _enable_dpi_awareness()
    package_root = core.get_package_root()
    try:
        root = tk.Tk()
    except Exception as exc:
        print(f"[错误] 无法创建图形界面：{exc}", file=sys.stderr)
        return 1
    DeployWizardApp(root, package_root)
    root.mainloop()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deploy_wizard",
        description="干部人事档案智能整档 V2.0 — 一键部署与环境体检",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="仅执行环境自检与部署资源检查，不创建窗口、不下载",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"干部人事档案智能整档 V2.0 部署向导 {core.VERSION}",
    )
    args = parser.parse_args(argv)

    if args.check_only:
        # 仅命令行体检：不创建窗口，直接输出结果并退出
        sys.exit(core.check_only(core.get_package_root()))

    return run_gui()


if __name__ == "__main__":
    sys.exit(main())
