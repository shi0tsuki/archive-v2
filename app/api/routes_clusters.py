# -*- coding: utf-8 -*-
"""相似异常簇聚合视图与一键批量确认/改类/剔除（自动跳过 manual_lock 件）。"""

from __future__ import annotations

from typing import Any, Optional

import numpy as np
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from ..core.db import BatchStore
from ..core.paths import get_batch_paths

router = APIRouter(prefix="/api/batches", tags=["clusters"])


def _compute_similar_clusters_in_memory(
    st: BatchStore,
    threshold: float = 0.86,
) -> list[dict[str, Any]]:
    """基于持久化 page_embeddings（float16）对标黄待复核材料做轻量余弦贪心聚类。"""
    mats = [
        m
        for m in st.list_materials(include_excluded=False, with_pages=True)
        if m.get("needs_review")
    ]
    if not mats:
        return []
    first_pids = [int(m["page_ids"][0]) for m in mats if m.get("page_ids")]
    emb_map = st.load_page_embeddings(first_pids)
    person_names: dict[str, str] = {}
    persons, _ = st.list_persons(limit=10000)
    for p in persons:
        person_names[p["person_id"]] = p.get("folder_name") or p.get("expected_name") or ""

    valid_items: list[tuple[dict[str, Any], Optional[np.ndarray]]] = []
    for m in mats:
        pids = m.get("page_ids") or []
        vec = emb_map.get(int(pids[0])) if pids else None
        if vec is not None:
            norm = float(np.linalg.norm(vec))
            if norm > 1e-6:
                vec = vec / norm
            else:
                vec = None
        valid_items.append((m, vec))

    # 若有向量则按余弦相似度聚合；否则按标准题名做轻量兜底分组
    groups: list[dict[str, Any]] = []
    for m, vec in valid_items:
        placed = False
        if vec is not None:
            for g in groups:
                if g["centroid"] is None:
                    continue
                sim = float(np.dot(vec, g["centroid"]))
                if sim >= threshold:
                    g["members"].append((m, sim))
                    n = len(g["members"])
                    g["centroid"] = (g["centroid"] * (n - 1) + vec) / n
                    cnorm = float(np.linalg.norm(g["centroid"]))
                    if cnorm > 1e-6:
                        g["centroid"] = g["centroid"] / cnorm
                    placed = True
                    break
        else:
            title_key = str(m.get("standard_title") or "").strip()
            if title_key:
                for g in groups:
                    if g["centroid"] is None and g["label"] == title_key:
                        g["members"].append((m, 1.0))
                        placed = True
                        break
        if not placed:
            groups.append(
                {
                    "label": str(m.get("standard_title") or "未命名材料"),
                    "centroid": vec.copy() if vec is not None else None,
                    "members": [(m, 1.0)],
                }
            )

    specs: list[dict[str, Any]] = []
    for idx, g in enumerate(groups, start=1):
        rep_m = g["members"][0][0]
        rep_pid = int(rep_m["page_ids"][0]) if rep_m.get("page_ids") else None
        avg_sim = sum(s for _, s in g["members"]) / len(g["members"])
        specs.append(
            {
                "cluster_id": f"c_{idx:03d}",
                "label_hint": g["label"],
                "rep_material_id": rep_m["material_id"],
                "rep_page_id": rep_pid,
                "member_ids": [m["material_id"] for m, _ in g["members"]],
                "avg_similarity": round(avg_sim, 4),
            }
        )
    st.replace_similar_clusters(specs)

    out: list[dict[str, Any]] = []
    for sp, g in zip(specs, groups):
        members_ui = []
        locked_cnt = 0
        for m, _ in g["members"]:
            if m.get("manual_lock"):
                locked_cnt += 1
            members_ui.append(
                {
                    "material_id": m["material_id"],
                    "person_id": m["person_id"],
                    "person_name": person_names.get(m["person_id"], ""),
                    "standard_title": m.get("standard_title"),
                    "category_no": m.get("category_no"),
                    "manual_lock": bool(m.get("manual_lock")),
                }
            )
        rep_m = g["members"][0][0]
        out.append(
            {
                "cluster_id": sp["cluster_id"],
                "label": sp["label_hint"],
                "size": len(members_ui),
                "locked_count": locked_cnt,
                "avg_similarity": sp["avg_similarity"],
                "suggested_category_no": int(rep_m["category_no"]) if str(rep_m.get("category_no") or "").isdigit() else 10,
                "suggested_sub_category": rep_m.get("sub_category"),
                "representative": {
                    "material_id": rep_m["material_id"],
                    "page_id": str(sp["rep_page_id"]) if sp["rep_page_id"] is not None else None,
                    "standard_title": rep_m.get("standard_title"),
                    "category_no": rep_m.get("category_no"),
                },
                "members": members_ui,
            }
        )
    out.sort(key=lambda x: x["size"], reverse=True)
    return out


@router.get("/{batch_id}/similar-clusters")
async def api_list_similar_clusters(
    batch_id: str,
    threshold: float = Query(default=0.86, ge=0.5, le=0.99),
) -> dict[str, Any]:
    bp = get_batch_paths(batch_id)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")
    with BatchStore(batch_id) as st:
        clusters = _compute_similar_clusters_in_memory(st, threshold=threshold)
    return {"batch_id": batch_id, "threshold": threshold, "clusters": clusters, "total": len(clusters)}


class ApplyClusterReq(BaseModel):
    action: str = "classify"  # classify | exclude
    category_no: Optional[int] = None
    sub_category: Optional[str] = None
    exclude_reason: Optional[str] = None
    material_ids: Optional[list[str]] = None


@router.post("/{batch_id}/similar-clusters/{cluster_id}/apply")
async def api_apply_similar_cluster(
    batch_id: str,
    cluster_id: str,
    req: ApplyClusterReq,
) -> dict[str, Any]:
    bp = get_batch_paths(batch_id)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")
    with BatchStore(batch_id) as st:
        target_ids = list(req.material_ids or [])
        if not target_ids:
            for cl in st.list_similar_clusters():
                if cl["cluster_id"] == cluster_id:
                    target_ids = list(cl.get("member_ids") or [])
                    break
        if not target_ids:
            raise HTTPException(status_code=404, detail=f"未找到簇成员：{cluster_id}")

        updated_cnt = 0
        skipped_locked = 0
        for mid in target_ids:
            mat = st.get_material(mid, with_pages=False)
            if not mat:
                continue
            if mat.get("manual_lock"):
                skipped_locked += 1
                continue
            if req.action == "exclude":
                st.update_material(
                    mid,
                    {
                        "is_excluded": True,
                        "exclude_reason": req.exclude_reason or f"相似簇批确认剔除（{cluster_id}）",
                        "needs_review": False,
                    },
                    actor="cluster_batch",
                )
            else:
                if req.category_no is None:
                    raise HTTPException(status_code=400, detail="归类操作必须指定 category_no")
                st.update_material(
                    mid,
                    {
                        "category_no": str(req.category_no),
                        "sub_category": req.sub_category or None,
                        "needs_review": False,
                        "source_stage": "manual",
                    },
                    actor="cluster_batch",
                )
            updated_cnt += 1

        st.mark_cluster_status(cluster_id, "applied")
        st.log_audit(
            target_type="cluster",
            target_id=cluster_id,
            action=f"batch_{req.action}",
            after={"updated_count": updated_cnt, "skipped_locked": skipped_locked},
        )
    return {
        "batch_id": batch_id,
        "cluster_id": cluster_id,
        "updated_count": updated_cnt,
        "skipped_locked": skipped_locked,
    }
