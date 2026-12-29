# -*- coding: utf-8 -*-
"""双轨无损导出 API：纸质四表+分层排序图片 / 电子多页 PDF+总台账（含异人门禁与本机目录工具）。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..core.db import BatchStore
from ..core.paths import get_batch_paths, get_paths, sanitize_batch_dir_name

router = APIRouter(prefix="/api/batches", tags=["export"])
tools_router = APIRouter(prefix="/api/export", tags=["export-tools"])


class ExportReq(BaseModel):
    paper: bool = True
    pdf: bool = True
    person_id: Optional[str] = None
    allow_unconfirmed_foreign: bool = False
    output_root: Optional[str] = None


class PickDirReq(BaseModel):
    initial_dir: Optional[str] = None


class OpenDirReq(BaseModel):
    path: str


def _format_link_mode_summary(paper_result: Optional[dict[str, Any]]) -> str:
    if not paper_result:
        return "仅导出电子归档 PDF"
    ls = paper_result.get("link_stats") or {}
    hl = int(ls.get("hardlink", 0) or 0)
    cp = int(ls.get("copy", 0) or 0)
    rot = int(ls.get("rotated", 0) or 0)
    miss = int(ls.get("missing", 0) or 0)
    total = hl + cp + rot
    if total == 0 and miss == 0:
        return "无排序图片输出"
    if cp == 0 and rot == 0 and miss == 0:
        return f"全部同盘硬链接（{hl} 张，零额外占盘）"
    parts = []
    if hl:
        parts.append(f"硬链接 {hl} 张")
    if cp:
        parts.append(f"跨盘复制 {cp} 张")
    if rot:
        parts.append(f"旋转转正 {rot} 张")
    if miss:
        parts.append(f"缺失源图 {miss} 张")
    return " / ".join(parts)


@router.get("/{batch_id}/exports")
async def api_list_exports(batch_id: str) -> dict[str, Any]:
    bp = get_batch_paths(batch_id)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")
    with BatchStore(batch_id) as st:
        has_unconf, unconf_cnt = st.has_unconfirmed_foreign()
        batch = st.get_batch() or {}
    batch_name = str(batch.get("name") or batch_id)
    safe_name = sanitize_batch_dir_name(batch_name, max_len=48)
    default_export_dir = get_paths()["v2_root"] / "exports" / safe_name
    # 兼容读取历史工作区内 exports 目录
    scan_dirs = [d for d in (default_export_dir, bp["exports"]) if d.is_dir()]
    files = []
    for exp_dir in scan_dirs:
        for f in sorted(exp_dir.rglob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
            if f.is_file():
                files.append(
                    {
                        "name": str(f.relative_to(exp_dir)),
                        "size_bytes": f.stat().st_size,
                        "mtime": f.stat().st_mtime,
                    }
                )
    return {
        "batch_id": batch_id,
        "batch_name": batch_name,
        "exports_dir": str(default_export_dir),
        "unconfirmed_foreign_count": unconf_cnt,
        "blocked_by_foreign": has_unconf,
        "exports": files[:100],
    }


@router.post("/{batch_id}/export")
async def api_run_export(batch_id: str, req: ExportReq) -> dict[str, Any]:
    bp = get_batch_paths(batch_id)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")
    if not req.paper and not req.pdf:
        raise HTTPException(status_code=400, detail="请至少选择一条导出轨道（paper 或 pdf）")

    # 异人串页安全门禁（默认阻断）
    with BatchStore(batch_id) as st:
        has_unconf, unconf_cnt = st.has_unconfirmed_foreign()
        batch = st.get_batch() or {}
    if has_unconf and not req.allow_unconfirmed_foreign:
        raise HTTPException(
            status_code=409,
            detail=f"当前批次尚有 {unconf_cnt} 页未确认的异人串页/整卷错名警告，默认阻断导出。请先复核确认，或勾选“强制放行”。",
        )

    batch_name = str(batch.get("name") or batch_id)
    safe_batch_name = sanitize_batch_dir_name(batch_name, max_len=48)
    raw_input_root = str(batch.get("input_root") or "").strip()

    if req.output_root and str(req.output_root).strip():
        base_out = Path(str(req.output_root).strip()).expanduser()
        try:
            resolved_base = base_out.resolve()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"导出目录路径非法：{req.output_root}") from exc
        output_root = resolved_base / safe_batch_name
    else:
        resolved_base = None
        output_root = (get_paths()["v2_root"] / "exports" / safe_batch_name).resolve()

    if raw_input_root:
        try:
            in_res = Path(raw_input_root).resolve()
            out_res = output_root.resolve()
            if (
                (resolved_base is not None and (resolved_base == in_res or in_res in resolved_base.parents))
                or out_res == in_res
                or in_res in out_res.parents
            ):
                raise HTTPException(status_code=400, detail="导出目标目录不能位于原始档案文件夹内或与其重合，请另选目录")
        except HTTPException:
            raise
        except Exception:
            pass

    try:
        output_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法创建导出目录：{output_root} ({exc})") from exc

    results: dict[str, Any] = {
        "batch_id": batch_id,
        "batch_name": batch_name,
        "export_root_dir": str(output_root),
        "exports_dir": str(output_root),
        "unconfirmed_foreign_count": unconf_cnt,
        "forced": bool(has_unconf and req.allow_unconfirmed_foreign),
    }

    try:
        from ..export import paper_exporter, pdf_exporter  # type: ignore
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"导出引擎模块尚未就绪：{exc}") from exc

    with BatchStore(batch_id) as st:
        try:
            if req.paper:
                if req.person_id:
                    results["paper"] = paper_exporter.export_person_paper(
                        st,
                        req.person_id,
                        output_root,
                        allow_unconfirmed_foreign=req.allow_unconfirmed_foreign,
                        export_images=True,
                    )
                else:
                    results["paper"] = paper_exporter.export_batch_paper(
                        st,
                        output_root,
                        allow_unconfirmed_foreign=req.allow_unconfirmed_foreign,
                        export_images=True,
                    )

            if req.pdf:
                if req.person_id:
                    r_pdf = pdf_exporter.export_person_pdf(
                        st,
                        req.person_id,
                        output_root,
                        allow_unconfirmed_foreign=req.allow_unconfirmed_foreign,
                    )
                    r_pdf.pop("manifest_rows", None)
                    results["pdf"] = r_pdf
                else:
                    results["pdf"] = pdf_exporter.export_batch_pdf(
                        st,
                        output_root,
                        allow_unconfirmed_foreign=req.allow_unconfirmed_foreign,
                    )
        except paper_exporter.ForeignPageBlockedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        results["link_mode_summary"] = _format_link_mode_summary(results.get("paper"))
        st.log_audit(
            target_type="export",
            target_id=batch_id,
            action="dual_export",
            after={
                "paper": req.paper,
                "pdf": req.pdf,
                "person_id": req.person_id,
                "forced": results["forced"],
                "export_root_dir": str(output_root),
                "link_mode_summary": results["link_mode_summary"],
            },
        )
    return results


def _run_tk_pick_dir(initial_dir: Optional[str] = None) -> dict[str, Any]:
    """在独立子进程中拉起原生文件夹选择弹窗，避免 FastAPI 线程与 Tcl 主线程冲突。"""
    code = (
        "import json, sys\n"
        "try:\n"
        "    import tkinter as tk\n"
        "    from tkinter import filedialog\n"
        "    root = tk.Tk()\n"
        "    root.withdraw()\n"
        "    try:\n"
        "        root.attributes('-topmost', True)\n"
        "    except Exception:\n"
        "        pass\n"
        "    init = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None\n"
        "    sel = filedialog.askdirectory(title='选择档案导出目标文件夹', initialdir=init, mustexist=False)\n"
        "    root.destroy()\n"
        "    print(json.dumps({'ok': True, 'path': sel or None, 'cancelled': not bool(sel)}, ensure_ascii=False))\n"
        "except Exception as exc:\n"
        "    print(json.dumps({'ok': False, 'unsupported': True, 'message': str(exc)}, ensure_ascii=False))\n"
    )
    init_arg = ""
    if initial_dir and Path(initial_dir).is_dir():
        init_arg = str(Path(initial_dir))
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, init_arg],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        out = (proc.stdout or "").strip().splitlines()
        if out:
            import json

            return json.loads(out[-1])
        return {"ok": False, "unsupported": True, "message": proc.stderr or "未获取到选择结果"}
    except Exception as exc:
        return {"ok": False, "unsupported": True, "message": f"无法打开系统目录选择器：{exc}"}


@tools_router.post("/pick-dir")
async def api_pick_export_dir(req: Optional[PickDirReq] = None) -> dict[str, Any]:
    init_dir = req.initial_dir if req else None
    return await asyncio.to_thread(_run_tk_pick_dir, init_dir)


@tools_router.post("/open-dir")
async def api_open_export_dir(req: OpenDirReq) -> dict[str, Any]:
    raw = str(req.path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="目录路径不能为空")
    target = Path(raw).expanduser()
    if not target.exists() or not target.is_dir():
        raise HTTPException(status_code=404, detail=f"目录不存在：{raw}")
    if hasattr(os, "startfile"):
        try:
            os.startfile(str(target.resolve()))  # type: ignore[attr-defined]
            return {"ok": True, "path": str(target.resolve())}
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"打开资源管理器失败：{exc}") from exc
    return {"ok": False, "unsupported": True, "path": str(target.resolve()), "message": "当前系统不支持直接打开资源管理器"}
