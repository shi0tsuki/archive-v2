# -*- coding: utf-8 -*-
"""V2.0 单阶段 GPU 显存硬隔离 OS 子进程工作器。

每个阶段由 pipeline.py 以独立子进程拉起，退出后操作系统自动彻底回收全部 CUDA Arena 与显存：
  --stage ocr      : PP-OCRv5 mobile + 多线程解码预取 + 缩略图 + 空白过滤 + 版面清洗
  --stage embed    : bge-small-zh-v1.5 ONNX -> float16 向量落盘 ocr_blobs.db + L1/L2 聚份
  --stage rerank   : bge-reranker-v2-m3 FP16 ONNX -> L3 邻接矩阵页序求解
  --stage llm      : Qwen3-4B-Instruct-2507 (--kv-unified) -> L4 歧义归属/页序裁决 + Stage 3 整份合并送审精判
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import random
import sys
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

import numpy as np

_V2_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_V2_ROOT) not in sys.path:
    sys.path.insert(0, str(_V2_ROOT))

from app.core.db import BatchStore, append_progress_event
from app.core.layout import (
    analyze_page_layout,
    compute_file_sha256,
    detect_blank_or_black_page,
    detect_red_seal_ratio,
    estimate_page_rotation_osd,
    normalize_ocr_lines,
    normalize_standard_title,
    save_thumbnail,
)
from app.core.llm_client import (
    Qwen3Server,
    build_material_prompt,
    call_json_chat,
    call_l4_attach_decision,
    call_l4_order_decision,
    load_v2_schema,
)
from app.core.ocr import ProductionOcrEngine, prefetch_decoded_images
from app.core.paths import load_settings, normalize_person_folder_name
from app.core.reorder import (
    AnonPageInput,
    OnnxEmbeddingEncoderV2,
    OnnxRerankerV2,
    apply_l4_attach_decisions,
    detect_foreign_pages,
    run_l1_grouping,
    run_l2_attach_untitled,
    run_l3_rerank_clusters,
)
from app.core.rules_engine import RulesEngineV2
from app.core.vlm_plugin import should_queue_for_vlm


def _check_paused(store: BatchStore) -> bool:
    b = store.get_batch()
    return bool(b and b.get("status") == "paused")


def _emit_progress(
    store: BatchStore,
    *,
    stage: str,
    message: str,
    level: str = "info",
    volume: str = "",
    file_name: str = "",
    done: Optional[int] = None,
    total: Optional[int] = None,
    extra: Optional[dict[str, Any]] = None,
) -> None:
    try:
        append_progress_event(
            store.logs_dir,
            stage=stage,
            message=message,
            level=level,
            volume=volume,
            file_name=file_name,
            done=done,
            total=total,
            extra=extra,
        )
    except Exception:
        pass


def run_stage_ocr(batch_id: str, settings: dict[str, Any]) -> int:
    ocr_cfg = settings.get("ocr", {}) or {}
    vlm_cfg = settings.get("vlm_fallback", {}) or {}
    rules = RulesEngineV2()

    with BatchStore(batch_id) as store:
        pending = store.list_pages(stage_status="imported", include_blank=True)
        if not pending:
            print("[stage_ocr] 无待识别页（已断点跳过）")
            _emit_progress(store, stage="stage1_ocr", message="OCR 无待识别页（已断点跳过）")
            return 0
        person_rows = store.list_persons(limit=100000)[0]
        person_expected = {p["person_id"]: p["expected_name"] for p in person_rows}
        person_folder = {p["person_id"]: p["folder_name"] for p in person_rows}
        seen_hashes: dict[str, int] = {}
        done_cnt = 0
        blank_cnt = 0
        total = len(pending)

        store.update_batch_state(
            current_stage="stage1_ocr",
            progress={"stage": "stage1_ocr", "done": 0, "total": total, "blanks": 0, "current_item": None},
        )
        _emit_progress(store, stage="stage1_ocr", message=f"开始 GPU OCR 识字，共 {total} 页待处理", done=0, total=total)

        with ProductionOcrEngine(
            require_gpu=True,
            use_cls=bool(ocr_cfg.get("use_cls", False)),
            cudnn_conv_algo_search=str(ocr_cfg.get("cudnn_conv_algo_search", "HEURISTIC")),
            arena_extend_strategy=str(ocr_cfg.get("arena_extend_strategy", "kSameAsRequested")),
            gpu_mem_limit_mb=int(ocr_cfg.get("gpu_mem_limit_mb", 3584)),
        ) as engine:
            for item, rgb, err in prefetch_decoded_images(
                pending,
                workers=int(ocr_cfg.get("decode_prefetch_workers", 4)),
                queue_size=int(ocr_cfg.get("prefetch_queue_size", 8)),
            ):
                if _check_paused(store):
                    print(f"[stage_ocr] 收到暂停信号，已在 {done_cnt}/{total} 页安全落盘")
                    _emit_progress(store, stage="stage1_ocr", message=f"收到暂停信号，已在 {done_cnt}/{total} 页安全落盘", level="warning", done=done_cnt, total=total)
                    return 0
                pid = int(item["page_id"])
                vol_name = person_folder.get(item["person_id"], "")
                rel_path = str(item.get("rel_path") or "")
                if err or rgb is None:
                    print(f"[stage_ocr] WARN 跳过损坏图片 {rel_path}: {err}")
                    done_cnt += 1
                    _emit_progress(
                        store,
                        stage="stage1_ocr",
                        message=f"跳过损坏图片：{rel_path} ({err})",
                        level="warning",
                        volume=vol_name,
                        file_name=rel_path,
                        done=done_cnt,
                        total=total,
                    )
                    store.update_batch_state(
                        current_stage="stage1_ocr",
                        progress={
                            "stage": "stage1_ocr",
                            "done": done_cnt,
                            "total": total,
                            "blanks": blank_cnt,
                            "current_item": {"volume": vol_name, "file_name": rel_path},
                        },
                    )
                    continue
                img_path = Path(item["abs_path"])
                sha = compute_file_sha256(img_path)
                is_dup = sha in seen_hashes
                seen_hashes.setdefault(sha, pid)
                rot_deg = estimate_page_rotation_osd(rgb) if ocr_cfg.get("enable_osd", True) else 0
                h, w = rgb.shape[:2]
                is_blank, blank_reason, _ = detect_blank_or_black_page(rgb)
                thumb_rel = f"{pid}.jpg"
                save_thumbnail(
                    rgb,
                    store.thumbs_dir / thumb_rel,
                    max_side=int(ocr_cfg.get("thumb_max_side", 360)),
                    quality=int(ocr_cfg.get("thumb_jpeg_quality", 78)),
                )
                store.upsert_page(
                    person_id=item["person_id"],
                    rel_path=item["rel_path"],
                    abs_path=item["abs_path"],
                    file_bytes=int(item["file_bytes"]),
                    sha256=sha,
                    width=w,
                    height=h,
                    rotation_deg=rot_deg,
                    is_blank=is_blank,
                    blank_reason=blank_reason,
                    is_duplicate=is_dup,
                    thumb_rel_path=thumb_rel,
                    stage_status="done" if is_blank else "preprocessed",
                )
                if is_blank:
                    blank_cnt += 1
                    done_cnt += 1
                    msg_line = f"[OCR {done_cnt}/{total}] 空白页过滤：{rel_path}（{blank_reason or 'blank'}）"
                else:
                    red_ratio = detect_red_seal_ratio(rgb)
                    res = engine.recognize(rgb)
                    lines = normalize_ocr_lines(res.boxes, res.texts, res.scores, res.img_w, res.img_h)
                    meta = analyze_page_layout(
                        lines,
                        expected_person_name=person_expected.get(item["person_id"], ""),
                        two_char_whitelist=rules.two_char_whitelist,
                        red_seal_ratio=red_ratio,
                    )
                    need_vlm, _ = should_queue_for_vlm(
                        meta,
                        low_ocr_conf_threshold=float(vlm_cfg.get("low_ocr_conf_threshold", 0.72)),
                        high_red_seal_ratio=float(vlm_cfg.get("high_red_seal_ratio", 0.035)),
                    )
                    next_status = "vlm_queued" if need_vlm else "ocred"
                    store.save_page_ocr(
                        page_id=pid,
                        ocr_ms=res.elapsed_ms,
                        meta=meta,
                        blob_payload={"img_w": res.img_w, "img_h": res.img_h, "lines": [ln.to_dict() for ln in lines]},
                        stage_status=next_status,
                    )
                    done_cnt += 1
                    t_hint = str(meta.get("merged_title") or "").strip()[:24]
                    msg_line = f"[OCR {done_cnt}/{total}] {rel_path}（{len(lines)}行, {res.elapsed_ms:.0f}ms）" + (f" · {t_hint}" if t_hint else "")

                _emit_progress(
                    store,
                    stage="stage1_ocr",
                    message=msg_line,
                    volume=vol_name,
                    file_name=rel_path,
                    done=done_cnt,
                    total=total,
                )
                store.update_batch_state(
                    current_stage="stage1_ocr",
                    progress={
                        "stage": "stage1_ocr",
                        "done": done_cnt,
                        "total": total,
                        "blanks": blank_cnt,
                        "current_item": {"volume": vol_name, "file_name": rel_path},
                    },
                )
        store.refresh_person_stats()
        _emit_progress(store, stage="stage1_ocr", message=f"GPU OCR 识字完成：共 {done_cnt}/{total} 页（空白 {blank_cnt}）", level="success", done=done_cnt, total=total)
    print(f"[stage_ocr] 完成 {done_cnt}/{total} 页（空白 {blank_cnt}）")
    return 0


def _build_anon_items_for_person(
    store: BatchStore,
    person: dict[str, Any],
    pages: list[dict[str, Any]],
    *,
    seed: int = 0,
) -> tuple[list[AnonPageInput], dict[str, dict[str, Any]]]:
    order = list(range(len(pages)))
    if seed:
        random.Random(seed).shuffle(order)
    anon_items: list[AnonPageInput] = []
    aid_to_page: dict[str, dict[str, Any]] = {}
    for seq, idx in enumerate(order):
        pg = pages[idx]
        aid = f"shuf_{seq:03d}"
        full_txt = "" if pg["is_blank"] else store.load_page_full_text(int(pg["page_id"]))
        ai = AnonPageInput(
            anon_id=aid,
            person_folder_label=person["expected_name"],
            width=int(pg["width"]),
            height=int(pg["height"]),
            is_blank=bool(pg["is_blank"]),
            merged_title=pg.get("merged_title"),
            corner_badges=tuple(pg.get("corner_badges") or ()),
            header_text=str(pg.get("header_text") or ""),
            footer_text=str(pg.get("footer_text") or ""),
            explicit_page_no=pg.get("explicit_page_no"),
            explicit_page_total=pg.get("explicit_page_total"),
            detected_names=tuple(pg.get("detected_names") or ()),
            table_cols=tuple(float(v) for v in (pg.get("table_cols") or ())),
            full_text=full_txt,
            head_text=full_txt[:260].strip(),
            tail_text=full_txt[-260:].strip(),
            line_count=int(pg.get("line_count") or 0),
            char_count=int(pg.get("char_count") or 0),
        )
        anon_items.append(ai)
        aid_to_page[aid] = pg
    return anon_items, aid_to_page


def run_stage_embed(batch_id: str, settings: dict[str, Any]) -> int:
    emb_cfg = settings.get("embedding", {}) or {}
    re_cfg = settings.get("reorder", {}) or {}
    rules = RulesEngineV2()
    tmp_dir = Path()

    with BatchStore(batch_id) as store:
        tmp_dir = store.logs_dir / "stage2_work"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        persons, _ = store.list_persons(limit=100000)
        total_p = len(persons)
        store.update_batch_state(
            current_stage="stage2_embed_l2",
            progress={"stage": "stage2_embed_l2", "done": 0, "total": total_p, "persons": total_p, "current_item": None},
        )
        _emit_progress(store, stage="stage2_embed_l2", message=f"开始向量编码与 L1/L2 聚份（共 {total_p} 人）", done=0, total=total_p)

        # 1. 为全部未嵌入非空白页生成 float16 Embedding 持久化进 ocr_blobs.db
        all_nb = store.list_pages(include_blank=False)
        existing = store.load_page_embeddings([int(p["page_id"]) for p in all_nb])
        need_emb = [p for p in all_nb if int(p["page_id"]) not in existing]
        if need_emb:
            _emit_progress(store, stage="stage2_embed_l2", message=f"正在计算 {len(need_emb)} 页语义向量（bge-small-zh-v1.5）…")
            texts = []
            pids = []
            for p in need_emb:
                ft = store.load_page_full_text(int(p["page_id"]))
                texts.append(f"{p.get('merged_title') or ''} {ft[:350]} {ft[-200:]}")
                pids.append(int(p["page_id"]))
            with OnnxEmbeddingEncoderV2(
                max_length=int(emb_cfg.get("max_length", 512)),
                require_gpu=True,
            ) as enc:
                vecs = enc.encode(texts, batch_size=int(emb_cfg.get("batch_size", 16)))
            store.save_page_embeddings(pids, vecs)
            for pid, v in zip(pids, vecs):
                existing[pid] = v
            _emit_progress(store, stage="stage2_embed_l2", message=f"向量编码完成：{len(need_emb)} 页已写入 ocr_blobs.db")

        # 2. 逐人执行异人检测 + L1 + L2（保存中间匿名簇与 L4 任务）
        for p_idx, person in enumerate(persons, start=1):
            pid_str = person["person_id"]
            vol_name = person["folder_name"]
            pages = store.list_pages(person_id=pid_str, include_blank=True)
            if not pages:
                continue
            anon_items, aid_to_page = _build_anon_items_for_person(store, person, pages)
            frep = detect_foreign_pages(anon_items, person["expected_name"])
            page_reasons = {
                int(aid_to_page[aid]["page_id"]): reason
                for aid, reason in frep["reasons"].items()
                if aid in aid_to_page
            }
            store.set_person_foreign_flags(
                pid_str,
                dominant_name=frep["dominant_detected_name"],
                whole_folder_mismatch=frep["whole_folder_mismatch"],
                page_reasons=page_reasons,
            )
            l1 = run_l1_grouping(anon_items, repeatable_titles=rules.repeatable_titles)
            emb_list = []
            for ai in anon_items:
                pg_id = int(aid_to_page[ai.anon_id]["page_id"])
                emb_list.append(existing.get(pg_id, np.zeros(512, dtype=np.float32)))
            emb_mat = np.vstack(emb_list) if emb_list else None
            l2_clusters, l4_tasks = run_l2_attach_untitled(
                anon_items,
                l1,
                emb_mat,
                attach_threshold=float(re_cfg.get("l2_attach_threshold", 0.48)),
                ambiguous_margin=float(re_cfg.get("l2_ambiguous_margin", 0.08)),
            )
            (tmp_dir / f"{pid_str}_l2.json").write_text(
                json.dumps(
                    {
                        "aid_to_page_id": {aid: int(pg["page_id"]) for aid, pg in aid_to_page.items()},
                        "anon_items": [x.to_safe_dict() for x in anon_items],
                        "clusters": l2_clusters,
                        "l4_tasks": l4_tasks,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            _emit_progress(
                store,
                stage="stage2_embed_l2",
                message=f"[向量聚份 {p_idx}/{total_p}] 卷「{vol_name}」异人检出 {len(page_reasons)} 页，L1/L2 聚出 {len(l2_clusters)} 份（待 L4 歧义 {len(l4_tasks)}）",
                volume=vol_name,
                file_name=f"L1/L2聚份（{len(pages)}页）",
                done=p_idx,
                total=total_p,
            )
            store.update_batch_state(
                current_stage="stage2_embed_l2",
                progress={
                    "stage": "stage2_embed_l2",
                    "done": p_idx,
                    "total": total_p,
                    "persons": total_p,
                    "current_item": {"volume": vol_name, "file_name": f"L1/L2聚份（{len(pages)}页）"},
                },
            )
        store.update_batch_state(
            current_stage="stage2_embed_l2",
            progress={"stage": "stage2_embed_l2", "done": total_p, "total": total_p, "persons": total_p, "current_item": None},
        )
    return 0


def _load_stage2_json(path: Path) -> tuple[list[AnonPageInput], dict[str, int], list[dict[str, Any]], list[dict[str, Any]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    anon_items = [
        AnonPageInput(
            anon_id=d["anon_id"],
            person_folder_label=d["person_folder_label"],
            width=int(d["width"]),
            height=int(d["height"]),
            is_blank=bool(d["is_blank"]),
            merged_title=d.get("merged_title"),
            corner_badges=tuple(d.get("corner_badges") or ()),
            header_text=str(d.get("header_text") or ""),
            footer_text=str(d.get("footer_text") or ""),
            explicit_page_no=d.get("explicit_page_no"),
            explicit_page_total=d.get("explicit_page_total"),
            detected_names=tuple(d.get("detected_names") or ()),
            table_cols=tuple(float(v) for v in (d.get("table_cols") or ())),
            full_text=str(d.get("full_text") or ""),
            head_text=str(d.get("head_text") or ""),
            tail_text=str(d.get("tail_text") or ""),
            line_count=int(d.get("line_count") or 0),
            char_count=int(d.get("char_count") or 0),
        )
        for d in data["anon_items"]
    ]
    return anon_items, data["aid_to_page_id"], data["clusters"], data["l4_tasks"]


def run_stage_rerank(batch_id: str, settings: dict[str, Any]) -> int:
    rr_cfg = settings.get("reranker", {}) or {}
    with BatchStore(batch_id) as store:
        tmp_dir = store.logs_dir / "stage2_work"
        persons, _ = store.list_persons(limit=100000)
        total_p = len(persons)
        store.update_batch_state(
            current_stage="stage2_rerank_l3",
            progress={"stage": "stage2_rerank_l3", "done": 0, "total": total_p, "persons": total_p, "current_item": None},
        )
        _emit_progress(store, stage="stage2_rerank_l3", message=f"开始 L3 Reranker 邻接页序重排（共 {total_p} 人）", done=0, total=total_p)
        with OnnxRerankerV2(max_length=int(rr_cfg.get("max_length", 384)), require_gpu=True) as rr:
            for p_idx, person in enumerate(persons, start=1):
                vol_name = person["folder_name"]
                pfile = tmp_dir / f"{person['person_id']}_l2.json"
                if not pfile.is_file():
                    continue
                anon_items, aid_map, clusters, l4_tasks = _load_stage2_json(pfile)
                l3 = run_l3_rerank_clusters(anon_items, clusters, rr)
                (tmp_dir / f"{person['person_id']}_l3.json").write_text(
                    json.dumps(
                        {
                            "aid_to_page_id": aid_map,
                            "anon_items": [x.to_safe_dict() for x in anon_items],
                            "clusters": l3,
                            "l4_tasks": l4_tasks,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                _emit_progress(
                    store,
                    stage="stage2_rerank_l3",
                    message=f"[页序重排 {p_idx}/{total_p}] 卷「{vol_name}」完成 {len(l3)} 份重排",
                    volume=vol_name,
                    file_name=f"L3重排（{len(l3)}份）",
                    done=p_idx,
                    total=total_p,
                )
                store.update_batch_state(
                    current_stage="stage2_rerank_l3",
                    progress={
                        "stage": "stage2_rerank_l3",
                        "done": p_idx,
                        "total": total_p,
                        "persons": total_p,
                        "current_item": {"volume": vol_name, "file_name": f"L3重排（{len(l3)}份）"},
                    },
                )
        store.update_batch_state(
            current_stage="stage2_rerank_l3",
            progress={"stage": "stage2_rerank_l3", "done": total_p, "total": total_p, "persons": total_p, "current_item": None},
        )
    return 0


def run_stage_llm(batch_id: str, settings: dict[str, Any]) -> int:
    llm_cfg = settings.get("llm", {}) or {}
    re_cfg = settings.get("reorder", {}) or {}
    rules = RulesEngineV2()
    schema = load_v2_schema()
    enable_l4 = bool(re_cfg.get("enable_l4_llm", True))

    with BatchStore(batch_id) as store:
        tmp_dir = store.logs_dir / "stage2_work"
        persons, _ = store.list_persons(limit=100000)
        person_folder = {p["person_id"]: p["folder_name"] for p in persons}
        total_p = len(persons)
        store.update_batch_state(
            current_stage="stage2_l4_llm",
            progress={"stage": "stage2_l4_llm", "done": 0, "total": total_p, "current_item": None},
        )
        _emit_progress(store, stage="stage2_l4_llm", message="正在启动 Qwen3-4B 推理服务并准备 L4 歧义裁决…", done=0, total=total_p)
        log_path = store.logs_dir / "qwen3_llama_server.log"

        with Qwen3Server(
            log_path=log_path,
            host=str(llm_cfg.get("host", "127.0.0.1")),
            port=int(llm_cfg.get("port", 8080)),
            ctx_size=int(llm_cfg.get("ctx_size", 24576)),
            slots=int(llm_cfg.get("slots", 4)),
            batch_size=int(llm_cfg.get("batch_size", 1024)),
            ubatch_size=int(llm_cfg.get("ubatch_size", 512)),
            cache_reuse=int(llm_cfg.get("cache_reuse", 256)),
            kv_type=str(llm_cfg.get("kv_type", "q8_0")),
            kv_unified=bool(llm_cfg.get("kv_unified", True)),
        ) as srv:
            _emit_progress(store, stage="stage2_l4_llm", message="Qwen3-4B 服务就绪，开始 L4 歧义续页归属与页序裁决")
            # 1. Stage 2 L4 歧义续页归属 + 低置信页序裁决 → 落盘 materials 表
            to_llm_classify: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
            for p_idx, person in enumerate(persons, start=1):
                pid_str = person["person_id"]
                vol_name = person["folder_name"]
                l3_file = tmp_dir / f"{pid_str}_l3.json"
                if not l3_file.is_file():
                    continue
                anon_items, aid_map, clusters, l4_tasks = _load_stage2_json(l3_file)
                page_lookup = {int(p["page_id"]): p for p in store.list_pages(person_id=pid_str, include_blank=True)}
                if enable_l4 and l4_tasks:
                    _emit_progress(
                        store,
                        stage="stage2_l4_llm",
                        message=f"[L4归属 {p_idx}/{total_p}] 卷「{vol_name}」有 {len(l4_tasks)} 个歧义续页待裁决",
                        volume=vol_name,
                        done=p_idx - 1,
                        total=total_p,
                    )
                    def _attach_cb(oc: dict[str, Any], cc: list[dict[str, Any]]) -> Optional[str]:
                        oid = str(oc.get("anon_id") or "")
                        real_pid = aid_map.get(oid)
                        fname = Path(str(page_lookup.get(real_pid, {}).get("rel_path") or oid)).name if real_pid else oid
                        _emit_progress(
                            store,
                            stage="stage2_l4_llm",
                            message=f"[L4续页裁决] 卷「{vol_name}」首图 {fname}（候选 {len(cc)} 份）",
                            volume=vol_name,
                            file_name=fname,
                        )
                        store.update_batch_state(
                            current_stage="stage2_l4_llm",
                            progress={
                                "stage": "stage2_l4_llm",
                                "done": p_idx - 1,
                                "total": total_p,
                                "current_item": {"volume": vol_name, "file_name": fname},
                            },
                        )
                        return call_l4_attach_decision(srv.base_url, oc, cc)

                    clusters = apply_l4_attach_decisions(anon_items, clusters, l4_tasks, _attach_cb)
                item_by_aid = {x.anon_id: x for x in anon_items}
                if enable_l4:
                    for c in clusters:
                        if c.get("needs_review") and 2 <= len(c.get("ordered_anon_ids", [])) <= 10:
                            first_pid = aid_map.get(c["ordered_anon_ids"][0])
                            fname = Path(str(page_lookup.get(first_pid, {}).get("rel_path") or "")).name if first_pid else str(c.get("cluster_id") or "")
                            _emit_progress(
                                store,
                                stage="stage2_l4_llm",
                                message=f"[L4页序裁决] 卷「{vol_name}」{fname}（共 {len(c['ordered_anon_ids'])} 页）",
                                volume=vol_name,
                                file_name=fname,
                            )
                            cards = [
                                {
                                    "anon_id": aid,
                                    "merged_title": item_by_aid[aid].merged_title,
                                    "explicit_page_no": item_by_aid[aid].explicit_page_no,
                                    "explicit_page_total": item_by_aid[aid].explicit_page_total,
                                    "head_text": item_by_aid[aid].head_text,
                                    "tail_text": item_by_aid[aid].tail_text,
                                }
                                for aid in c["ordered_anon_ids"]
                            ]
                            new_ord = call_l4_order_decision(srv.base_url, cards)
                            if new_ord:
                                c["ordered_anon_ids"] = new_ord
                                c["order_source"] = f"{c.get('order_source', 'l3')}+l4"

                # 将聚类结果 + 空白页写入 materials（先跑规则直通层）
                mat_specs: list[dict[str, Any]] = []
                for c in clusters:
                    pids = [aid_map[aid] for aid in c["ordered_anon_ids"] if aid in aid_map]
                    if not pids:
                        continue
                    pg_objs = [page_lookup[p] for p in pids]
                    p_texts = [store.load_page_full_text(p) for p in pids]
                    merged_full = "\n\n".join(p_texts)
                    all_dates = []
                    for pg in pg_objs:
                        all_dates.extend(pg.get("date_candidates") or [])
                    rule_res = rules.score_material(
                        is_blank=False,
                        merged_title=pg_objs[0].get("merged_title"),
                        corner_badges=pg_objs[0].get("corner_badges"),
                        header_text=pg_objs[0].get("header_text") or "",
                        footer_text=pg_objs[-1].get("footer_text") or "",
                        full_text=merged_full,
                        date_candidates=all_dates,
                    )
                    mid = f"m_{uuid.uuid4().hex[:12]}"
                    name_conflict = any(pg.get("is_foreign") for pg in pg_objs)
                    det_name = next((pg["detected_names"][0] for pg in pg_objs if pg.get("detected_names")), None)
                    spec = {
                        "material_id": mid,
                        "cluster_id": c["cluster_id"],
                        "page_ids": pids,
                        "category_no": rule_res["category_no"],
                        "sub_category": rule_res["sub_category"],
                        "is_excluded": rule_res["is_excluded"],
                        "exclude_reason": rule_res["exclude_reason"],
                        "standard_title": rule_res["standard_title"],
                        "document_date": rule_res["document_date"],
                        "date_candidates": all_dates[:12],
                        "person_name_detected": det_name,
                        "name_conflict": name_conflict,
                        "confidence": 0.96 if rule_res["rule_high_conf"] else 0.55,
                        "source_stage": "fastpath" if rule_res["rule_high_conf"] else "llm_qwen3",
                        "needs_review": bool(c.get("needs_review") or name_conflict),
                        "order_source": str(c.get("order_source") or "l1"),
                    }
                    mat_specs.append(spec)
                    if not rule_res["rule_high_conf"]:
                        to_llm_classify.append((pid_str, spec, pg_objs))

                # 空白废页直接独立入剔除隔离池
                for pg in page_lookup.values():
                    if pg["is_blank"]:
                        mat_specs.append(
                            {
                                "material_id": f"m_{uuid.uuid4().hex[:12]}",
                                "page_ids": [int(pg["page_id"])],
                                "category_no": "EXCLUDE",
                                "sub_category": None,
                                "is_excluded": True,
                                "exclude_reason": pg.get("blank_reason") or "pure_white_blank",
                                "standard_title": "空白页",
                                "confidence": 1.0,
                                "source_stage": "blank",
                                "needs_review": False,
                                "order_source": "blank_filter",
                            }
                        )
                store.replace_person_materials(pid_str, mat_specs, respect_manual_lock=True)
                store.update_batch_state(
                    current_stage="stage2_l4_llm",
                    progress={
                        "stage": "stage2_l4_llm",
                        "done": p_idx,
                        "total": total_p,
                        "current_item": {"volume": vol_name, "file_name": f"已落盘 {len(mat_specs)} 份"},
                    },
                )
                _emit_progress(
                    store,
                    stage="stage2_l4_llm",
                    message=f"[L4/直通 {p_idx}/{total_p}] 卷「{vol_name}」完成聚份落盘（{len(mat_specs)} 份）",
                    volume=vol_name,
                    done=p_idx,
                    total=total_p,
                )

            # 2. Stage 3 并发整份合并送审 Qwen3-4B（仅非直通难例！）
            total_llm = len(to_llm_classify)
            llm_lock = threading.Lock()
            done_llm = 0
            store.update_batch_state(
                current_stage="stage3_llm",
                progress={"stage": "stage3_llm", "done": 0, "total": total_llm, "current_item": None},
            )
            _emit_progress(
                store,
                stage="stage3_llm",
                message=f"进入整份精判分类阶段：共 {total_llm} 份难例待 Qwen3-4B 审理",
                done=0,
                total=total_llm,
            )

            def _classify_one(task: tuple[str, dict[str, Any], list[dict[str, Any]]]) -> None:
                nonlocal done_llm
                pid_s, spec, pg_objs = task
                vol_n = person_folder.get(pid_s, "")
                first_rel = str(pg_objs[0].get("rel_path") or "") if pg_objs else ""
                first_name = Path(first_rel).name if first_rel else str(spec.get("standard_title") or "")
                label_file = f"{first_name}（共{len(pg_objs)}页）"
                _emit_progress(
                    store,
                    stage="stage3_llm",
                    message=f"[LLM 开始] 卷「{vol_n}」{label_file}",
                    volume=vol_n,
                    file_name=label_file,
                    total=total_llm,
                )
                p_texts = [store.load_page_full_text(int(pg["page_id"])) for pg in pg_objs]
                prompt = build_material_prompt(
                    title=str(pg_objs[0].get("merged_title") or ""),
                    corner_badges=list(pg_objs[0].get("corner_badges") or []),
                    page_texts=p_texts,
                    max_total_chars=int(llm_cfg.get("max_material_chars", 3200)),
                    head_keep_chars=int(llm_cfg.get("head_keep_chars", 1800)),
                    tail_keep_chars=int(llm_cfg.get("tail_keep_chars", 1200)),
                )
                t0 = time.perf_counter()
                res = call_json_chat(
                    srv.base_url,
                    prompt,
                    schema=schema,
                    temperature=float(llm_cfg.get("temperature", 0.1)),
                    presence_penalty=float(llm_cfg.get("presence_penalty", 0.0)),
                    max_tokens=int(llm_cfg.get("max_tokens", 1536)),
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                cat_desc = "未解析"
                if res.get("ok") and res.get("schema_ok") and isinstance(res.get("parsed"), dict):
                    p = res["parsed"]
                    cat = p.get("category_no")
                    is_excl = bool(p.get("is_excluded") or str(cat) == "EXCLUDE")
                    excl_reason = p.get("exclude_reason") if is_excl else None
                    conf = float(p.get("confidence", 0.0))

                    # 1. 标准题名规范化（统一全角括号、剥离填写说明括注、年度表补齐年度）
                    head_snip = p_texts[0][:250] if p_texts else ""
                    tail_snip = p_texts[-1][-250:] if p_texts else ""
                    full_merged = "\n\n".join(p_texts)
                    raw_title = str(p.get("standard_title") or spec["standard_title"] or "").strip()
                    norm_title = normalize_standard_title(
                        raw_title,
                        fallback_texts=[head_snip, tail_snip],
                    ) or str(spec["standard_title"] or "未命名材料")

                    # 2. 规则剔除词二次防线（防 LLM 输出“思想汇报”等却误标 is_excluded=false）
                    if not is_excl:
                        corner_txt = " ".join(str(b) for b in (pg_objs[0].get("corner_badges") or [])) if pg_objs else ""
                        header_txt = str(pg_objs[0].get("header_text") or "") if pg_objs else ""
                        merged_orig_t = str(pg_objs[0].get("merged_title") or "") if pg_objs else ""
                        rule_excl, rule_excl_reason, _ = rules._check_exclude(
                            is_blank=False,
                            title=norm_title.replace(" ", ""),
                            corner_text=corner_txt.replace(" ", ""),
                            header_text=header_txt.replace(" ", ""),
                            body_head=full_merged[:900].replace(" ", ""),
                            body_all=full_merged.replace(" ", ""),
                        )
                        if not rule_excl and merged_orig_t and merged_orig_t != norm_title:
                            rule_excl, rule_excl_reason, _ = rules._check_exclude(
                                is_blank=False,
                                title=merged_orig_t.replace(" ", ""),
                                corner_text=corner_txt.replace(" ", ""),
                                header_text=header_txt.replace(" ", ""),
                                body_head=full_merged[:900].replace(" ", ""),
                                body_all=full_merged.replace(" ", ""),
                            )
                        if rule_excl:
                            is_excl = True
                            cat = "EXCLUDE"
                            excl_reason = rule_excl_reason

                    # 3. 跨大类二级子目强校验（禁止 5/6/8 类错挂 4-1）
                    clean_sub: Optional[str] = None
                    if not is_excl:
                        clean_sub = rules.sanitize_sub_category(cat, p.get("sub_category"))
                        if clean_sub is None and cat is not None:
                            try:
                                cat_int = int(str(cat).strip())
                                subs_cfg = rules.config.get("subcategories", {}) or {}
                                cat_subs = subs_cfg.get(cat_int) or subs_cfg.get(str(cat_int))
                                if isinstance(cat_subs, dict) and cat_subs:
                                    matched = rules._match_sub_category(
                                        cat_int,
                                        norm_title.replace(" ", ""),
                                        full_merged[:900].replace(" ", ""),
                                    )
                                    clean_sub = rules.sanitize_sub_category(cat_int, matched)
                            except (TypeError, ValueError):
                                clean_sub = None

                    cat_desc = "剔除隔离" if is_excl else f"第{cat}类" + (f"({clean_sub})" if clean_sub else "")
                    store.update_material(
                        spec["material_id"],
                        {
                            "category_no": "EXCLUDE" if is_excl else cat,
                            "sub_category": None if is_excl else clean_sub,
                            "is_excluded": is_excl,
                            "exclude_reason": excl_reason if is_excl else None,
                            "standard_title": norm_title,
                            "document_date": p.get("document_date") or spec["document_date"],
                            "date_candidates": p.get("date_candidates") or spec["date_candidates"],
                            "confidence": conf,
                            "ambiguous_reason": p.get("ambiguous_reason"),
                            "source_stage": "llm_qwen3",
                            "needs_review": bool(conf < 0.70 or p.get("ambiguous_reason") or spec["name_conflict"]),
                        },
                        actor="llm_qwen3",
                    )
                with llm_lock:
                    done_llm += 1
                    cur_done = done_llm
                _emit_progress(
                    store,
                    stage="stage3_llm",
                    message=f"[LLM {cur_done}/{total_llm}] 卷「{vol_n}」{label_file} → {cat_desc}（{elapsed_ms:.0f}ms）",
                    volume=vol_n,
                    file_name=label_file,
                    done=cur_done,
                    total=total_llm,
                )
                store.update_batch_state(
                    current_stage="stage3_llm",
                    progress={
                        "stage": "stage3_llm",
                        "done": cur_done,
                        "total": total_llm,
                        "current_item": {"volume": vol_n, "file_name": label_file},
                    },
                )

            slots = max(1, int(llm_cfg.get("slots", 4)))
            if to_llm_classify:
                with concurrent.futures.ThreadPoolExecutor(max_workers=slots) as ex:
                    futs = [ex.submit(_classify_one, t) for t in to_llm_classify]
                    for fut in concurrent.futures.as_completed(futs):
                        fut.result()

            # 3. 执行类内排序与自动编号（保护 manual_lock）
            store.update_batch_state(
                current_stage="stage5_numbering",
                progress={"stage": "stage5_numbering", "done": 0, "total": total_p, "current_item": None},
            )
            _emit_progress(store, stage="stage5_numbering", message=f"开始类内排序与自动规则编号（共 {total_p} 人）", done=0, total=total_p)
            for p_idx, person in enumerate(persons, start=1):
                vol_n = person["folder_name"]
                mats = store.list_materials(person_id=person["person_id"], include_excluded=True, with_pages=False)
                sorted_mats = rules.sort_and_assign_codes(mats)
                for m in sorted_mats:
                    store.update_material(
                        m["material_id"],
                        {
                            "sort_seq": m["sort_seq"],
                            "archive_code": m.get("archive_code"),
                            "sub_category": m.get("sub_category"),
                            "document_date": m.get("document_date"),
                            "needs_review": m.get("needs_review", False),
                        },
                        actor="numbering",
                    )
                _emit_progress(
                    store,
                    stage="stage5_numbering",
                    message=f"[编号 {p_idx}/{total_p}] 卷「{vol_n}」完成 {len(sorted_mats)} 份档号编制",
                    volume=vol_n,
                    done=p_idx,
                    total=total_p,
                )
                store.update_batch_state(
                    current_stage="stage5_numbering",
                    progress={
                        "stage": "stage5_numbering",
                        "done": p_idx,
                        "total": total_p,
                        "current_item": {"volume": vol_n, "file_name": f"编号 {len(sorted_mats)} 份"},
                    },
                )
        # 4. 清理 stage2_work 中冗余的临时全文 JSON（严格保留 thumbs/ 不动）
        cleaned_tmp = 0
        if tmp_dir.is_dir():
            for pattern in ("*_l2.json", "*_l3.json"):
                for f in tmp_dir.glob(pattern):
                    try:
                        f.unlink()
                        cleaned_tmp += 1
                    except OSError:
                        pass
        if cleaned_tmp:
            _emit_progress(
                store,
                stage="stage5_numbering",
                message=f"已清理临时中间文件 {cleaned_tmp} 个（stage2_work/*_l2.json、*_l3.json）",
            )
        store.refresh_person_stats()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="V2.0 GPU 阶段硬隔离 OS 子进程工作器")
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--stage", required=True, choices=["ocr", "embed", "rerank", "llm"])
    args = parser.parse_args()
    settings = load_settings()
    if args.stage == "ocr":
        return run_stage_ocr(args.batch_id, settings)
    if args.stage == "embed":
        return run_stage_embed(args.batch_id, settings)
    if args.stage == "rerank":
        return run_stage_rerank(args.batch_id, settings)
    if args.stage == "llm":
        return run_stage_llm(args.batch_id, settings)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
