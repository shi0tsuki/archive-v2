# -*- coding: utf-8 -*-
"""V2.0 双模式批次流水线控制器（供 FastAPI 后端与命令行回归统一调用）。

公共接口（契约见 board #45）：
  - import_batch_images(batch_id)
  - start_batch_async(batch_id)
  - pause_batch(batch_id)
  - resume_batch(batch_id)
  - recompute_batch_rules(batch_id, new_rules_path=None)
  - rebuild_similar_clusters(batch_id, similarity_threshold=0.78)
  - get_runtime_status(batch_id)
  - query_gpu_stats()
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .db import BatchStore, append_progress_event, read_progress_events_since
from .paths import get_batch_paths, get_paths, get_v2_root, load_settings, normalize_person_folder_name
from .rules_engine import RulesEngineV2, build_similar_review_clusters


_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}
_ACTIVE_THREADS: dict[str, threading.Thread] = {}
_ACTIVE_PROCS: dict[str, subprocess.Popen[Any]] = {}
_RUNTIME_LOGS: dict[str, list[dict[str, Any]]] = {}
_GPU_HISTORY: list[dict[str, Any]] = []
_CTRL_LOCK = threading.RLock()


def query_gpu_stats() -> dict[str, Any]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.used,memory.free,temperature.gpu,power.draw,clocks.sm",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
        parts = [p.strip() for p in out.splitlines()[0].split(",")]
        return {
            "ok": True,
            "timestamp": time.time(),
            "name": parts[0],
            "memory_total_mib": float(parts[1]),
            "memory_used_mib": float(parts[2]),
            "memory_free_mib": float(parts[3]),
            "temperature_c": float(parts[4]),
            "power_draw_w": float(parts[5]),
            "clocks_sm_mhz": float(parts[6]),
        }
    except Exception as exc:
        return {"ok": False, "timestamp": time.time(), "error": str(exc)}


def _wait_vram_settle(baseline_used: float, tolerance_mib: float = 400.0, timeout_s: float = 25.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        g = query_gpu_stats()
        if g.get("ok") and float(g["memory_used_mib"]) <= baseline_used + tolerance_mib:
            return
        time.sleep(1.0)


def _record_event(
    batch_id: str,
    msg: str,
    stage: str = "",
    *,
    level: str = "info",
    volume: str = "",
    file_name: str = "",
    done: Optional[int] = None,
    total: Optional[int] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    try:
        logs_dir = get_batch_paths(batch_id)["logs"]
        ev = append_progress_event(
            logs_dir,
            stage=stage,
            message=msg,
            level=level,
            volume=volume,
            file_name=file_name,
            done=done,
            total=total,
            extra=extra,
        )
    except Exception:
        ev = {
            "seq": 0,
            "ts": round(time.time(), 3),
            "level": level,
            "stage": stage,
            "message": msg,
            "volume": volume,
            "file_name": file_name,
        }
    with _CTRL_LOCK:
        buf = _RUNTIME_LOGS.setdefault(batch_id, [])
        buf.append(ev)
        if len(buf) > 500:
            del buf[:-500]
    return ev


def compute_overall_progress(
    status: str,
    current_stage: str,
    progress_dict: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """统一计算全局权重进度（0.0–100.0）与标准化 7 步阶段 ID。"""
    prog = progress_dict if isinstance(progress_dict, dict) else {}
    st = str(status or "").lower().strip()
    cs = str(current_stage or prog.get("stage") or "idle").lower().strip()

    def _ratio() -> float:
        d = prog.get("done")
        t = prog.get("total")
        try:
            if d is not None and t is not None and float(t) > 0:
                return max(0.0, min(1.0, float(d) / float(t)))
        except (TypeError, ValueError):
            pass
        return 0.0

    def _detail(unit: str) -> str:
        d = prog.get("done")
        t = prog.get("total")
        if d is not None and t is not None and int(t) > 0:
            return f"{int(d)}/{int(t)} {unit}"
        return ""

    current_item = prog.get("current_item")
    if not isinstance(current_item, dict):
        current_item = None

    # 完成态直接 100%
    if st in ("review", "exported") or cs in ("ready_for_review", "review", "exported"):
        return {
            "stage_key": "review",
            "stage_label_cn": "已就绪 · 待复核" if st != "exported" else "已导出完成",
            "stage_detail": _detail("份") or "全部处理完成",
            "progress_pct": 100.0,
            "completed": True,
            "current_item": None,
        }

    # 按阶段权重映射（import 0-5, ocr 5-45, embed 45-55, rerank 55-65, l4 65-78, llm 78-95, numbering 95-99）
    r = _ratio()
    if cs in ("import", "imported"):
        p_cnt = prog.get("persons")
        pg_cnt = prog.get("pages")
        detail = f"{p_cnt} 人 / {pg_cnt} 页" if p_cnt is not None and pg_cnt is not None else "正在扫描目录"
        return {
            "stage_key": "import",
            "stage_label_cn": "扫描导入",
            "stage_detail": detail,
            "progress_pct": 5.0 if cs == "imported" else round(0.0 + 5.0 * r, 1),
            "completed": False,
            "current_item": current_item,
        }
    if cs in ("stage1_ocr", "ocr", "preprocess"):
        return {
            "stage_key": "ocr",
            "stage_label_cn": "GPU OCR 识字",
            "stage_detail": _detail("页") or "加载 PP-OCRv5 引擎中…",
            "progress_pct": round(5.0 + 40.0 * r, 1),
            "completed": False,
            "current_item": current_item,
        }
    if cs in ("stage2_embed_l2", "embed"):
        return {
            "stage_key": "embed",
            "stage_label_cn": "向量聚份与异人检测",
            "stage_detail": _detail("人") or "生成页面向量中…",
            "progress_pct": round(45.0 + 10.0 * r, 1),
            "completed": False,
            "current_item": current_item,
        }
    if cs in ("stage2_rerank_l3", "rerank"):
        return {
            "stage_key": "rerank",
            "stage_label_cn": "Reranker 页序重排",
            "stage_detail": _detail("人") or "L3 邻接重排中…",
            "progress_pct": round(55.0 + 10.0 * r, 1),
            "completed": False,
            "current_item": current_item,
        }
    if cs == "stage2_l4_llm":
        return {
            "stage_key": "llm",
            "stage_label_cn": "Qwen3 L4 歧义裁决",
            "stage_detail": _detail("人") or "启动 Qwen3-4B 服务中…",
            "progress_pct": round(65.0 + 13.0 * r, 1),
            "completed": False,
            "current_item": current_item,
        }
    if cs in ("stage3_llm", "llm"):
        return {
            "stage_key": "llm",
            "stage_label_cn": "Qwen3 整份精判分类",
            "stage_detail": _detail("份") or "大模型并发分类中…",
            "progress_pct": round(78.0 + 17.0 * r, 1),
            "completed": False,
            "current_item": current_item,
        }
    if cs in ("stage5_numbering", "numbering", "clusters"):
        return {
            "stage_key": "numbering",
            "stage_label_cn": "规则编号与相似簇聚合",
            "stage_detail": _detail("人") or "生成档号与待复核簇…",
            "progress_pct": round(95.0 + 4.0 * (1.0 if cs == "clusters" else r), 1),
            "completed": False,
            "current_item": current_item,
        }

    # 默认 pending / idle / failed
    fallback_pct = float(prog.get("progress_pct") or 0.0)
    return {
        "stage_key": "import",
        "stage_label_cn": "等待启动" if st in ("pending", "idle", "") else ("已暂停" if st == "paused" else ("执行失败" if st == "failed" else cs)),
        "stage_detail": "",
        "progress_pct": round(max(0.0, min(100.0, fallback_pct)), 1),
        "completed": False,
        "current_item": current_item,
    }


def import_batch_images(batch_id: str) -> dict[str, Any]:
    """只读扫描 input_root（一人一文件夹），增量注册 persons 与 pages 到 state.db。"""
    with BatchStore(batch_id) as store:
        batch = store.get_batch()
        if not batch:
            raise ValueError(f"未找到批次: {batch_id}")
        input_root = Path(batch["input_root"])
        if not input_root.is_dir():
            raise FileNotFoundError(f"原始档案目录不存在: {input_root}")
        rules = RulesEngineV2()
        person_dirs = sorted(p for p in input_root.iterdir() if p.is_dir())
        existing_rels = {str(p.get("rel_path") or "") for p in store.list_pages(include_blank=True)}
        total_imgs = 0
        added_imgs = 0
        for pdir in person_dirs:
            expected = normalize_person_folder_name(pdir.name)
            pid = store.upsert_person(pdir.name, expected)
            for img in sorted(f for f in pdir.rglob("*") if f.is_file() and f.suffix.lower() in _IMAGE_EXTS):
                rel = img.relative_to(input_root).as_posix()
                total_imgs += 1
                if rel in existing_rels:
                    continue
                store.upsert_page(
                    person_id=pid,
                    rel_path=rel,
                    abs_path=str(img.resolve()),
                    file_bytes=img.stat().st_size,
                    stage_status="imported",
                )
                existing_rels.add(rel)
                added_imgs += 1
        store.refresh_person_stats()
        store.update_batch_state(
            current_stage="imported",
            rules_version=rules.version,
            progress={"stage": "imported", "persons": len(person_dirs), "pages": total_imgs, "added_pages": added_imgs},
        )
        return {"persons": len(person_dirs), "pages": total_imgs, "added_pages": added_imgs}


def _run_worker_subprocess(batch_id: str, stage: str, baseline_vram: float) -> int:
    worker_py = get_v2_root() / "app" / "core" / "worker_runner.py"
    py_exe = get_paths()["venv_python"]
    if not py_exe.is_file():
        py_exe = Path(sys.executable)
    cmd = [str(py_exe), str(worker_py), "--batch-id", batch_id, "--stage", stage]
    _record_event(batch_id, f"启动独立 GPU 子进程阶段: {stage}", stage)
    proc = subprocess.Popen(cmd, cwd=str(get_v2_root()))
    with _CTRL_LOCK:
        _ACTIVE_PROCS[batch_id] = proc
    try:
        while proc.poll() is None:
            g = query_gpu_stats()
            if g.get("ok"):
                with _CTRL_LOCK:
                    _GPU_HISTORY.append(g)
                    if len(_GPU_HISTORY) > 240:
                        del _GPU_HISTORY[:-240]
            time.sleep(0.5)
        code = int(proc.returncode or 0)
    finally:
        with _CTRL_LOCK:
            _ACTIVE_PROCS.pop(batch_id, None)
    _wait_vram_settle(baseline_vram)
    return code


def run_batch_blocking(batch_id: str, *, stages: tuple[str, ...] = ("ocr", "embed", "rerank", "llm")) -> None:
    """按 OS 子进程硬隔离顺序执行全部阶段，支持中断暂停与断点续传。"""
    with BatchStore(batch_id) as store:
        store.update_batch_state(status="running", last_error="")
    try:
        import_res = import_batch_images(batch_id)
        _record_event(batch_id, f"导入完成: {import_res['persons']} 人 / {import_res['pages']} 页", "import")

        base_g = query_gpu_stats()
        base_vram = float(base_g["memory_used_mib"]) if base_g.get("ok") else 0.0

        for st in stages:
            with BatchStore(batch_id) as store:
                if (store.get_batch() or {}).get("status") == "paused":
                    _record_event(batch_id, f"批次已暂停，停止于阶段 {st} 前", st)
                    return
            rc = _run_worker_subprocess(batch_id, st, base_vram)
            if rc != 0:
                raise RuntimeError(f"阶段 {st} 子进程异常退出 (exit={rc})")
            _record_event(batch_id, f"阶段 {st} 完成", st)

        clusters = rebuild_similar_clusters(batch_id)
        _record_event(batch_id, f"已构建相似待复核簇: {len(clusters)} 组", "clusters")
        with BatchStore(batch_id) as store:
            cur_status = (store.get_batch() or {}).get("status")
            stats = store.get_batch_summary_stats()
            if cur_status != "paused":
                store.update_batch_state(
                    status="review",
                    current_stage="ready_for_review",
                    progress={
                        "stage": "ready_for_review",
                        "progress_pct": 100.0,
                        "persons": stats["person_count"],
                        "pages": stats["page_count"],
                        "materials": stats["material_count"],
                    },
                )
        if cur_status != "paused":
            _record_event(
                batch_id,
                f"全部整理完成！共 {stats['person_count']} 人 / {stats['page_count']} 页 / {stats['material_count']} 份材料，请进入主复核工作台核对。",
                "ready_for_review",
                level="success",
            )
    except Exception as exc:
        _record_event(batch_id, f"流水线异常: {exc}", "error", level="error")
        with BatchStore(batch_id) as store:
            store.update_batch_state(status="failed", last_error=str(exc))


def start_batch_async(batch_id: str, *, stages: tuple[str, ...] = ("ocr", "embed", "rerank", "llm")) -> dict[str, Any]:
    with _CTRL_LOCK:
        t = _ACTIVE_THREADS.get(batch_id)
        if t and t.is_alive():
            return {"ok": True, "already_running": True, "batch_id": batch_id}
        th = threading.Thread(target=run_batch_blocking, args=(batch_id,), kwargs={"stages": stages}, daemon=True)
        _ACTIVE_THREADS[batch_id] = th
        th.start()
    return {"ok": True, "started": True, "batch_id": batch_id}


def pause_batch(batch_id: str) -> dict[str, Any]:
    with BatchStore(batch_id) as store:
        store.update_batch_state(status="paused")
    _record_event(batch_id, "已发送暂停请求（将在当前页落盘后停止）", "pause")
    return {"ok": True, "batch_id": batch_id, "status": "paused"}


def resume_batch(batch_id: str) -> dict[str, Any]:
    return start_batch_async(batch_id)


def recompute_batch_rules(batch_id: str, new_rules_path: Optional[Path] = None) -> dict[str, Any]:
    """依据已持久化的 OCR/日期候选秒级热重算全部未锁定材料的分类与编号（免重跑 OCR 与重排）。"""
    t0 = time.perf_counter()
    rules = RulesEngineV2(new_rules_path)
    touched_persons = 0
    touched_materials = 0
    skipped_locked = 0

    with BatchStore(batch_id) as store:
        persons, _ = store.list_persons(limit=100000)
        for person in persons:
            pid_str = person["person_id"]
            mats = store.list_materials(person_id=pid_str, include_excluded=True, with_pages=True)
            updated_list: list[dict[str, Any]] = []
            for m in mats:
                if m["manual_lock"]:
                    skipped_locked += 1
                    updated_list.append(m)
                    continue
                pgs = m.get("pages") or []
                is_blank = bool(pgs and all(pg["is_blank"] for pg in pgs))
                merged_txt = "\n\n".join(store.load_page_full_text(int(pg["page_id"])) for pg in pgs if not pg["is_blank"])
                title_for_sub = (pgs[0].get("merged_title") if pgs else None) or m.get("standard_title") or ""
                sc = rules.score_material(
                    is_blank=is_blank,
                    merged_title=title_for_sub,
                    corner_badges=pgs[0].get("corner_badges") if pgs else [],
                    header_text=pgs[0].get("header_text") if pgs else "",
                    footer_text=pgs[-1].get("footer_text") if pgs else "",
                    full_text=merged_txt,
                    date_candidates=m.get("date_candidates") or [],
                )
                m_copy = dict(m)
                if sc["rule_high_conf"] or sc["is_excluded"]:
                    m_copy["category_no"] = sc["category_no"]
                    m_copy["sub_category"] = sc["sub_category"]
                    m_copy["is_excluded"] = sc["is_excluded"]
                    m_copy["exclude_reason"] = sc["exclude_reason"]
                elif not m_copy.get("is_excluded") and str(m_copy.get("category_no") or "").isdigit():
                    # 保持原大类不变时，仍根据最新规则热重算二级子目（支撑新增/修改/移除任意 1–10 类子目）
                    m_copy["sub_category"] = rules._match_sub_category(
                        int(m_copy["category_no"]),
                        str(title_for_sub).replace(" ", ""),
                        merged_txt[:900].replace(" ", ""),
                    )
                if m.get("date_candidates"):
                    m_copy["document_date"] = rules.select_primary_date(m["date_candidates"])
                updated_list.append(m_copy)

            sorted_mats = rules.sort_and_assign_codes(updated_list)
            for m in sorted_mats:
                if m.get("manual_lock"):
                    continue
                store.update_material(
                    m["material_id"],
                    {
                        "sort_seq": m["sort_seq"],
                        "archive_code": m.get("archive_code"),
                        "category_no": m.get("category_no"),
                        "sub_category": m.get("sub_category"),
                        "is_excluded": m.get("is_excluded"),
                        "exclude_reason": m.get("exclude_reason"),
                        "document_date": m.get("document_date"),
                        "needs_review": m.get("needs_review", False),
                    },
                    actor="rules_recompute",
                )
                touched_materials += 1
            touched_persons += 1
        store.update_batch_state(rules_version=rules.version)
        store.log_audit(
            target_type="rules",
            action="recompute_batch",
            actor="rules_recompute",
            after={"rules_version": rules.version, "touched_materials": touched_materials, "skipped_locked": skipped_locked},
        )
        store.refresh_person_stats()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "rules_version": rules.version,
        "elapsed_ms": elapsed_ms,
        "persons": touched_persons,
        "materials_updated": touched_materials,
        "manual_lock_skipped": skipped_locked,
    }


def rebuild_similar_clusters(batch_id: str, similarity_threshold: float = 0.78) -> list[dict[str, Any]]:
    with BatchStore(batch_id) as store:
        all_mats = store.list_materials(include_excluded=False, with_pages=True)
        pending = [m for m in all_mats if m.get("needs_review") and not m.get("manual_lock")]
        page_ids = [int(m["page_ids"][0]) for m in pending if m.get("page_ids")]
        embs = store.load_page_embeddings(page_ids)
        clusters = build_similar_review_clusters(pending, embs, similarity_threshold=similarity_threshold)
        store.replace_similar_clusters(clusters)
        return clusters


def get_runtime_status(batch_id: str) -> dict[str, Any]:
    with BatchStore(batch_id) as store:
        batch = store.get_batch()
        stats = store.get_batch_summary_stats()
        logs, last_seq = read_progress_events_since(store.logs_dir, last_seq=0, limit=50)
    b = batch or {}
    prog_info = compute_overall_progress(
        str(b.get("status") or "pending"),
        str(b.get("current_stage") or "idle"),
        b.get("progress") or {},
    )
    with _CTRL_LOCK:
        running = bool(_ACTIVE_THREADS.get(batch_id) and _ACTIVE_THREADS[batch_id].is_alive())
        if not logs:
            logs = list(_RUNTIME_LOGS.get(batch_id, [])[-30:])
        gpu_hist = list(_GPU_HISTORY[-60:])
    return {
        "batch": batch,
        "stats": stats,
        "running": running,
        "recent_logs": logs,
        "last_seq": last_seq,
        "progress_pct": prog_info["progress_pct"],
        "stage_key": prog_info["stage_key"],
        "stage_label_cn": prog_info["stage_label_cn"],
        "stage_detail": prog_info["stage_detail"],
        "completed": prog_info["completed"],
        "current_item": prog_info["current_item"],
        "gpu_current": query_gpu_stats(),
        "gpu_history": gpu_hist,
    }
