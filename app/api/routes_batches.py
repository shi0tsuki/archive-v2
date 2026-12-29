# -*- coding: utf-8 -*-
"""批次队列、后台流水线启停/断点续传与 SSE 实时监控（含 nvidia-smi GPU 遥测）。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncGenerator, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..core.db import (
    BatchStore,
    create_batch,
    delete_batch_workspace,
    find_existing_batch,
    list_all_batches,
    read_progress_events_since,
)
from ..core.paths import get_batch_paths
from ..core.pipeline import compute_overall_progress

router = APIRouter(prefix="/api/batches", tags=["batches"])


class CreateBatchReq(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    input_root: str = Field(..., min_length=1)
    mode: str = Field(default="bulk", pattern="^(bulk|incremental)$")
    chunk_size: int = Field(default=200, ge=1, le=5000)
    reuse_if_exists: bool = Field(default=False)


def _enrich_batch_payload(batch: dict[str, Any]) -> dict[str, Any]:
    stats = batch.get("stats") or {}
    mat_cnt = int(stats.get("material_count") or 0)
    fp_cnt = int(stats.get("fastpath_count") or 0)
    stats_out = dict(stats)
    stats_out["fastpath_ratio"] = (fp_cnt / mat_cnt) if mat_cnt > 0 else 0.0
    stats_out["pending_material_count"] = int(stats.get("needs_review_count") or 0)
    stats_out["foreign_count"] = int(stats.get("unconfirmed_foreign_pages") or 0)
    out = dict(batch)
    out["stats"] = stats_out
    prog = batch.get("progress") or {}
    if isinstance(prog, str):
        try:
            prog = json.loads(prog)
        except Exception:
            prog = {}
    pinfo = compute_overall_progress(
        str(batch.get("status") or "pending"),
        str(batch.get("current_stage") or "idle"),
        prog,
    )
    out["stage_key"] = pinfo["stage_key"]
    out["stage_label_cn"] = pinfo["stage_label_cn"]
    out["stage_detail"] = pinfo["stage_detail"]
    out["progress_pct"] = pinfo["progress_pct"]
    out["completed"] = pinfo["completed"]
    out["current_item"] = pinfo["current_item"]
    return out


def _ensure_batch_exists(batch_id: str) -> Path:
    bp = get_batch_paths(batch_id)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")
    return bp["root"]


def _probe_gpu_snapshot() -> dict[str, Any]:
    """轻量调用 nvidia-smi 采集瞬时显存/温度/功耗/利用率（失败时优雅降级）。"""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"available": False}
        line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            return {"available": False}

        def _num(val: str, default: float = 0.0) -> float:
            try:
                return float(val)
            except ValueError:
                return default

        return {
            "available": True,
            "name": parts[0],
            "mem_used_mb": _num(parts[1]),
            "mem_total_mb": _num(parts[2], 8192.0),
            "temp_c": _num(parts[3]),
            "power_w": _num(parts[4]),
            "util_pct": _num(parts[5]),
        }
    except Exception:
        return {"available": False}


def _try_import_pipeline() -> Optional[Any]:
    try:
        from ..core import pipeline  # type: ignore

        return pipeline
    except Exception:
        return None


@router.get("")
async def api_list_batches() -> dict[str, Any]:
    items = [_enrich_batch_payload(b) for b in list_all_batches()]
    return {"batches": items, "total": len(items)}


@router.post("")
async def api_create_batch(req: CreateBatchReq) -> dict[str, Any]:
    root = Path(req.input_root)
    if not root.exists() or not root.is_dir():
        raise HTTPException(status_code=400, detail=f"原始档案目录不存在或不可访问：{req.input_root}")
    clean_name = req.name.strip()
    if req.reuse_if_exists:
        existing = find_existing_batch(clean_name, str(root))
        if existing:
            out = _enrich_batch_payload(existing)
            out["reused"] = True
            return out
    created = create_batch(name=clean_name, input_root=str(root), mode=req.mode)
    with BatchStore(created["batch_id"]) as st:
        st.update_batch_state(progress={"chunk_size": req.chunk_size, "progress_pct": 0.0})
        st.log_audit(
            target_type="batch",
            target_id=created["batch_id"],
            action="create",
            after={"name": clean_name, "input_root": str(root), "mode": req.mode, "chunk_size": req.chunk_size},
        )
        fresh = st.get_batch() or created
        fresh["stats"] = st.get_batch_summary_stats()
    out = _enrich_batch_payload(fresh)
    out["reused"] = False
    return out


@router.delete("/{batch_id}")
async def api_delete_batch(batch_id: str) -> dict[str, Any]:
    _ensure_batch_exists(batch_id)
    with BatchStore(batch_id) as st:
        batch = st.get_batch() or {}
    cur_status = str(batch.get("status") or "").lower()
    is_running = cur_status == "running"
    pl = _try_import_pipeline()
    if not is_running and pl and hasattr(pl, "get_runtime_status"):
        try:
            rt = pl.get_runtime_status(batch_id)
            if isinstance(rt, dict) and rt.get("running"):
                is_running = True
        except Exception:
            pass
    if is_running:
        raise HTTPException(status_code=409, detail="批次正在运行中，请先暂停后再删除")
    delete_batch_workspace(batch_id)
    return {"ok": True, "deleted_batch_id": batch_id}


@router.get("/{batch_id}")
async def api_get_batch(batch_id: str) -> dict[str, Any]:
    _ensure_batch_exists(batch_id)
    with BatchStore(batch_id) as st:
        batch = st.get_batch()
        if not batch:
            raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")
        batch["stats"] = st.get_batch_summary_stats()
    pl = _try_import_pipeline()
    if pl and hasattr(pl, "get_runtime_status"):
        try:
            batch["runtime"] = pl.get_runtime_status(batch_id)
        except Exception:
            batch["runtime"] = None
    return _enrich_batch_payload(batch)


@router.post("/{batch_id}/start")
async def api_start_batch(batch_id: str) -> dict[str, Any]:
    _ensure_batch_exists(batch_id)
    pl = _try_import_pipeline()
    if pl and hasattr(pl, "start_batch_async"):
        res = pl.start_batch_async(batch_id)
        return {"batch_id": batch_id, "status": "running", "message": "已启动后台整档流水线", "detail": res}
    with BatchStore(batch_id) as st:
        st.update_batch_state(status="running", current_stage="preprocess")
        st.log_audit(target_type="batch", target_id=batch_id, action="start_requested")
    return {"batch_id": batch_id, "status": "running", "message": "流水线模块未就绪，已记录启动状态"}


@router.post("/{batch_id}/pause")
async def api_pause_batch(batch_id: str) -> dict[str, Any]:
    _ensure_batch_exists(batch_id)
    pl = _try_import_pipeline()
    if pl and hasattr(pl, "pause_batch"):
        res = pl.pause_batch(batch_id)
        return {"batch_id": batch_id, "status": "paused", "message": "已发送优雅暂停指令", "detail": res}
    with BatchStore(batch_id) as st:
        st.update_batch_state(status="paused")
        st.log_audit(target_type="batch", target_id=batch_id, action="pause_requested")
    return {"batch_id": batch_id, "status": "paused", "message": "已标记批次暂停"}


@router.post("/{batch_id}/resume")
async def api_resume_batch(batch_id: str) -> dict[str, Any]:
    _ensure_batch_exists(batch_id)
    pl = _try_import_pipeline()
    if pl and hasattr(pl, "resume_batch"):
        res = pl.resume_batch(batch_id)
        return {"batch_id": batch_id, "status": "running", "message": "已触发断点续传", "detail": res}
    with BatchStore(batch_id) as st:
        st.update_batch_state(status="running")
        st.log_audit(target_type="batch", target_id=batch_id, action="resume_requested")
    return {"batch_id": batch_id, "status": "running", "message": "已标记断点续传"}


@router.get("/{batch_id}/events")
async def api_batch_events(
    batch_id: str,
    request: Request,
    once: bool = False,
    since_seq: int = 0,
) -> StreamingResponse:
    """SSE 实时推送批次进度、阶段、增量去重日志与 GPU 显存/温度/功耗曲线。"""
    _ensure_batch_exists(batch_id)

    async def event_gen() -> AsyncGenerator[str, None]:
        pl = _try_import_pipeline()
        cursor_seq = max(0, int(since_seq))
        logs_dir = get_batch_paths(batch_id)["logs"]
        first_tick = True
        while True:
            if await request.is_disconnected():
                break
            with BatchStore(batch_id) as st:
                batch = st.get_batch() or {}
                stats = st.get_batch_summary_stats()
            enriched = _enrich_batch_payload({**batch, "stats": stats})
            prog = batch.get("progress") or {}
            runtime = None
            if pl and hasattr(pl, "get_runtime_status"):
                try:
                    runtime = pl.get_runtime_status(batch_id)
                except Exception:
                    runtime = None

            gpu_data = _probe_gpu_snapshot()
            if runtime and isinstance(runtime.get("gpu_current"), dict) and runtime["gpu_current"].get("ok"):
                gc = runtime["gpu_current"]
                gpu_data = {
                    "available": True,
                    "name": gc.get("name", "GPU"),
                    "mem_used_mb": gc.get("memory_used_mib", 0.0),
                    "mem_total_mb": gc.get("memory_total_mib", 8192.0),
                    "temp_c": gc.get("temperature_c", 0.0),
                    "power_w": gc.get("power_draw_w", 0.0),
                    "util_pct": gc.get("util_pct"),
                }

            rt_batch = (runtime or {}).get("batch") or {}
            cur_status = str(rt_batch.get("status") or batch.get("status", "pending"))
            cur_stage = str(rt_batch.get("current_stage") or batch.get("current_stage", "idle"))
            cur_prog = rt_batch.get("progress") if isinstance(rt_batch.get("progress"), dict) else prog
            pinfo = compute_overall_progress(cur_status, cur_stage, cur_prog)

            lim = 80 if (first_tick and cursor_seq == 0) else 120
            new_logs, newest_seq = read_progress_events_since(logs_dir, last_seq=cursor_seq, limit=lim)
            if new_logs:
                cursor_seq = newest_seq
            elif newest_seq > cursor_seq:
                cursor_seq = newest_seq
            first_tick = False

            payload = {
                "batch_id": batch_id,
                "ts": time.time(),
                "status": cur_status,
                "current_stage": cur_stage,
                "stage_key": pinfo["stage_key"],
                "stage_label_cn": pinfo["stage_label_cn"],
                "stage_detail": pinfo["stage_detail"],
                "progress_pct": pinfo["progress_pct"],
                "completed": pinfo["completed"],
                "current_item": pinfo["current_item"],
                "last_seq": cursor_seq,
                "new_logs": new_logs,
                "eta_text": (runtime or {}).get("eta_text", cur_prog.get("eta_text", "--")),
                "stats": enriched["stats"],
                "gpu": gpu_data,
            }
            if new_logs:
                payload["log"] = str(new_logs[-1].get("message") or "")
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if once:
                break
            await asyncio.sleep(1.0)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
