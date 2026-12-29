# -*- coding: utf-8 -*-
"""三栏主复核工作台 API：人员队列、单人工作区、原图/缩略图无损旋转流、拆合份/改类/拖拽/锁定/剔除/恢复。"""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from ..core.db import BatchStore, list_all_batches
from ..core.paths import get_batch_paths

router = APIRouter(prefix="/api", tags=["review"])


def _lock_str_to_num(level: Any) -> int:
    if isinstance(level, bool):
        return 2 if level else 0
    if isinstance(level, int):
        return max(0, min(2, level))
    s = str(level or "").lower().strip()
    if s in ("red", "2"):
        return 2
    if s in ("yellow", "1"):
        return 1
    return 0


def _lock_num_to_str(level: int) -> tuple[bool, str]:
    if level >= 2:
        return True, "red"
    if level == 1:
        return True, "yellow"
    return False, "none"


def _locate_batch_for_person(person_id: str) -> str:
    for b in list_all_batches():
        bid = b["batch_id"]
        with BatchStore(bid) as st:
            if st.get_person(person_id) is not None:
                return bid
    raise HTTPException(status_code=404, detail=f"未找到人员：{person_id}")


def _locate_batch_for_material(material_id: str) -> str:
    for b in list_all_batches():
        bid = b["batch_id"]
        with BatchStore(bid) as st:
            if st.get_material(material_id, with_pages=False) is not None:
                return bid
    raise HTTPException(status_code=404, detail=f"未找到材料：{material_id}")


def _locate_batch_for_page(page_id: int, hint_batch_id: Optional[str] = None) -> str:
    if hint_batch_id:
        bp = get_batch_paths(hint_batch_id)
        if bp["state_db"].is_file():
            with BatchStore(hint_batch_id) as st:
                if st.get_page(page_id) is not None:
                    return hint_batch_id
    for b in list_all_batches():
        bid = b["batch_id"]
        with BatchStore(bid) as st:
            if st.get_page(page_id) is not None:
                return bid
    raise HTTPException(status_code=404, detail=f"未找到页面：{page_id}")


def _serialize_page_for_ui(p: dict[str, Any]) -> dict[str, Any]:
    out = dict(p)
    out["page_id"] = str(p["page_id"])
    rel = str(p.get("rel_path") or "")
    out["file_name"] = Path(rel).name if rel else str(p["page_id"])
    out["lock_level_num"] = _lock_str_to_num(p.get("lock_level") or p.get("manual_lock"))
    return out


def _serialize_material_for_ui(m: dict[str, Any]) -> dict[str, Any]:
    out = dict(m)
    cat_raw = m.get("category_no")
    if cat_raw is not None and str(cat_raw).isdigit():
        out["category_no"] = int(cat_raw)
    out["manual_lock"] = _lock_str_to_num(m.get("lock_level") if m.get("manual_lock") else "none")
    out["lock_level"] = m.get("lock_level") or ("red" if out["manual_lock"] >= 2 else ("yellow" if out["manual_lock"] == 1 else "none"))
    if "pages" in m:
        out["pages"] = [_serialize_page_for_ui(p) for p in (m.get("pages") or [])]
        out["page_ids"] = [str(p["page_id"]) for p in (m.get("pages") or [])]
    return out


# ==================== 人员列表与工作区 ====================

@router.get("/batches/{batch_id}/persons")
async def api_list_persons(
    batch_id: str,
    filter: str = Query(default="all", pattern="^(all|foreign|pending)$"),
    search: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    bp = get_batch_paths(batch_id)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")
    offset = (page - 1) * page_size
    with BatchStore(batch_id) as st:
        items, total = st.list_persons(filter_mode=filter, search=search, offset=offset, limit=page_size)
        # 补充无日期份数用于左栏徽章展示
        for it in items:
            mats = st.list_materials(person_id=it["person_id"], include_excluded=False, with_pages=False)
            it["missing_date_count"] = sum(1 for m in mats if not m.get("document_date"))
    return {
        "batch_id": batch_id,
        "items": items,
        "persons": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/persons/{person_id}/workspace")
async def api_person_workspace(person_id: str) -> dict[str, Any]:
    batch_id = _locate_batch_for_person(person_id)
    with BatchStore(batch_id) as st:
        person = st.get_person(person_id)
        if not person:
            raise HTTPException(status_code=404, detail=f"未找到人员：{person_id}")
        all_mats = st.list_materials(person_id=person_id, include_excluded=True, with_pages=True)
        formal = [_serialize_material_for_ui(m) for m in all_mats if not m.get("is_excluded")]
        excluded = [_serialize_material_for_ui(m) for m in all_mats if m.get("is_excluded")]
        has_unconf, unconf_cnt = st.has_unconfirmed_foreign()
    return {
        "batch_id": batch_id,
        "person": person,
        "materials": formal,
        "excluded_materials": excluded,
        "batch_unconfirmed_foreign": has_unconf,
        "batch_unconfirmed_foreign_count": unconf_cnt,
    }


# ==================== 图像流与无损旋转记录 ====================

@router.get("/pages/{page_id}/image")
async def api_page_image(
    page_id: int,
    batch_id: Optional[str] = Query(default=None),
    kind: str = Query(default="full", pattern="^(thumb|full)$"),
    rotation: Optional[int] = Query(default=None),
) -> Response:
    bid = _locate_batch_for_page(page_id, batch_id)
    with BatchStore(bid) as st:
        pg = st.get_page(page_id)
        thumbs_dir = st.thumbs_dir
    if not pg:
        raise HTTPException(status_code=404, detail=f"未找到页面：{page_id}")

    deg = int(rotation if rotation is not None else (pg.get("rotation_deg") or 0)) % 360
    src_path: Optional[Path] = None
    if kind == "thumb" and pg.get("thumb_rel_path"):
        cand = thumbs_dir / str(pg["thumb_rel_path"])
        if cand.is_file():
            src_path = cand
    if src_path is None:
        raw = Path(str(pg.get("abs_path") or ""))
        if raw.is_file():
            src_path = raw
    if src_path is None:
        raise HTTPException(status_code=404, detail=f"图像文件不存在：{pg.get('abs_path')}")

    # 无旋转且为原图直出时直接 FileResponse（零拷贝最快）
    if deg == 0 and kind == "full":
        return FileResponse(str(src_path))

    # 需要旋转或现场生成缩略图时在内存处理，严禁修改原始扫描文件
    try:
        from PIL import Image  # type: ignore

        with Image.open(src_path) as im:
            im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
            if kind == "thumb":
                im.thumbnail((240, 320))
            if deg in (90, 180, 270):
                # PIL rotate 逆时针为正，前端顺时针 90° 对应 -90°
                im = im.rotate(-deg, expand=True)
            buf = io.BytesIO()
            quality = 78 if kind == "thumb" else 88
            im.save(buf, format="JPEG", quality=quality)
            return Response(content=buf.getvalue(), media_type="image/jpeg")
    except Exception as exc:
        if kind == "full" and deg == 0:
            return FileResponse(str(src_path))
        raise HTTPException(status_code=500, detail=f"图像处理失败：{exc}") from exc


class RotatePageReq(BaseModel):
    rotation_deg: int
    batch_id: Optional[str] = None


@router.post("/pages/{page_id}/rotate")
async def api_rotate_page(page_id: int, req: RotatePageReq) -> dict[str, Any]:
    deg = int(req.rotation_deg) % 360
    if deg not in (0, 90, 180, 270):
        raise HTTPException(status_code=400, detail="旋转角度必须为 0/90/180/270")
    bid = _locate_batch_for_page(page_id, req.batch_id)
    with BatchStore(bid) as st:
        st.update_page_rotation(page_id, deg)
        st.log_audit(target_type="page", target_id=str(page_id), action="rotate", after={"rotation_deg": deg})
    return {"page_id": str(page_id), "rotation_deg": deg}


class ConfirmForeignReq(BaseModel):
    confirmed: bool = True
    batch_id: Optional[str] = None


@router.post("/pages/{page_id}/confirm-foreign")
async def api_confirm_foreign_page(page_id: int, req: ConfirmForeignReq) -> dict[str, Any]:
    bid = _locate_batch_for_page(page_id, req.batch_id)
    with BatchStore(bid) as st:
        pg = st.get_page(page_id)
        st.confirm_foreign_page(page_id, req.confirmed)
        if pg:
            st.clear_person_mismatch_if_resolved(str(pg["person_id"]))
        st.log_audit(
            target_type="page",
            target_id=str(page_id),
            action="confirm_foreign",
            after={"confirmed": req.confirmed},
        )
    return {"page_id": str(page_id), "foreign_confirmed": req.confirmed}


# ==================== 份/页人工微调 ====================

class ReorderPagesReq(BaseModel):
    person_id: Optional[str] = None
    page_ids: list[str] = Field(..., min_length=1)
    target_material_id: str
    anchor_page_id: Optional[str] = None
    position: str = Field(default="end", pattern="^(before|after|end)$")


@router.post("/materials/reorder")
async def api_reorder_pages(req: ReorderPagesReq) -> dict[str, Any]:
    bid = _locate_batch_for_material(req.target_material_id)
    drag_pids = [int(p) for p in req.page_ids]
    with BatchStore(bid) as st:
        target = st.get_material(req.target_material_id, with_pages=True)
        if not target:
            raise HTTPException(status_code=404, detail="目标材料不存在")
        # 1) 先确保所有被拖拽页归入目标材料
        existing = [int(p) for p in target["page_ids"]]
        if not set(drag_pids).issubset(set(existing)):
            target = st.move_pages_to_material(drag_pids, req.target_material_id)
            existing = [int(p) for p in target["page_ids"]]
        # 2) 按 anchor_page_id 与 position 重排页序
        rest = [p for p in existing if p not in drag_pids]
        if req.anchor_page_id is not None and req.position in ("before", "after"):
            anc = int(req.anchor_page_id)
            if anc in rest:
                idx = rest.index(anc) + (0 if req.position == "before" else 1)
                new_order = rest[:idx] + drag_pids + rest[idx:]
            else:
                new_order = rest + drag_pids
        else:
            new_order = rest + drag_pids
        updated = st.reorder_material_pages(req.target_material_id, new_order)
    return _serialize_material_for_ui(updated)


class SplitMaterialReq(BaseModel):
    person_id: Optional[str] = None
    page_ids: list[str] = Field(..., min_length=1)


@router.post("/materials/split")
async def api_split_material(req: SplitMaterialReq) -> dict[str, Any]:
    first_pid = int(req.page_ids[0])
    bid = _locate_batch_for_page(first_pid)
    with BatchStore(bid) as st:
        # 查找该页所属材料
        all_mats = st.list_materials(person_id=req.person_id, include_excluded=True, with_pages=True)
        owner = next((m for m in all_mats if first_pid in m.get("page_ids", [])), None)
        if not owner:
            raise HTTPException(status_code=404, detail=f"未找到包含页面 {first_pid} 的材料")
        if owner["page_ids"].index(first_pid) == 0:
            raise HTTPException(status_code=400, detail="不能从份的第 1 页拆分，请选中第 2 页及以后的页面")
        left, right = st.split_material(owner["material_id"], first_pid)
    return {
        "left": _serialize_material_for_ui(left),
        "right": _serialize_material_for_ui(right),
    }


class MergeMaterialsReq(BaseModel):
    person_id: Optional[str] = None
    material_ids: list[str] = Field(..., min_length=2)


@router.post("/materials/merge")
async def api_merge_materials(req: MergeMaterialsReq) -> dict[str, Any]:
    bid = _locate_batch_for_material(req.material_ids[0])
    with BatchStore(bid) as st:
        merged = st.merge_materials(req.material_ids)
    return _serialize_material_for_ui(merged)


class TransferReq(BaseModel):
    batch_id: Optional[str] = None
    source_person_id: str
    target_person_id: str
    material_id: Optional[str] = None
    page_id: Optional[Any] = None
    transfer_all_foreign: bool = False


@router.post("/materials/transfer")
async def api_transfer_material(req: TransferReq) -> dict[str, Any]:
    """逻辑划转单页、单份或整卷全部异人页至同批次另一人员（磁盘原图绝对只读）。"""
    bid = req.batch_id or _locate_batch_for_person(req.source_person_id)
    bp = get_batch_paths(bid)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{bid}")
    pid_int: Optional[int] = None
    if req.page_id is not None and str(req.page_id).strip() != "":
        try:
            pid_int = int(req.page_id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"非法 page_id：{req.page_id}") from exc
    try:
        with BatchStore(bid) as st:
            res = st.transfer_to_person(
                req.source_person_id,
                req.target_person_id,
                material_id=req.material_id,
                page_id=pid_int,
                transfer_all_foreign=bool(req.transfer_all_foreign),
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return res


class PatchMaterialReq(BaseModel):
    category_no: Optional[Any] = None
    sub_category: Optional[str] = None
    archive_code: Optional[str] = None
    standard_title: Optional[str] = None
    document_date: Optional[str] = None
    follow_status: Optional[str] = None
    manual_lock: Optional[Any] = None
    needs_review: Optional[int] = None
    name_conflict: Optional[int] = None


@router.patch("/materials/{material_id}")
async def api_patch_material(material_id: str, req: PatchMaterialReq) -> dict[str, Any]:
    bid = _locate_batch_for_material(material_id)
    updates: dict[str, Any] = {}
    if req.category_no is not None:
        updates["category_no"] = str(req.category_no)
    if req.sub_category is not None:
        updates["sub_category"] = req.sub_category or None
    if req.archive_code is not None:
        updates["archive_code"] = req.archive_code or None
    if req.standard_title is not None:
        updates["standard_title"] = req.standard_title
    if req.document_date is not None:
        updates["document_date"] = req.document_date or None
    if req.follow_status is not None:
        updates["follow_status"] = req.follow_status
    if req.needs_review is not None:
        updates["needs_review"] = bool(req.needs_review)
    if req.manual_lock is not None:
        lv = _lock_str_to_num(req.manual_lock)
        is_locked, lv_str = _lock_num_to_str(lv)
        updates["manual_lock"] = is_locked
        updates["lock_level"] = lv_str

    with BatchStore(bid) as st:
        mat = st.get_material(material_id, with_pages=True)
        if not mat:
            raise HTTPException(status_code=404, detail="材料不存在")
        # 人工确认「是本人，保留归档」时，自动解除该材料下所有关联页异人标记并刷新人员统计/整卷错名阻断
        if req.name_conflict == 0:
            now = time.time()
            with st._lock:
                for pid in mat.get("page_ids", []):
                    st.state_conn.execute(
                        "UPDATE pages SET is_foreign = 0, foreign_confirmed = 1, foreign_reason = NULL, updated_at = ? WHERE page_id = ?",
                        (now, int(pid)),
                    )
                st.state_conn.execute(
                    "UPDATE materials SET name_conflict = 0, updated_at = ? WHERE material_id = ?",
                    (now, material_id),
                )
                st.state_conn.commit()
            st.clear_person_mismatch_if_resolved(str(mat["person_id"]))
            st.log_audit(
                target_type="material",
                target_id=material_id,
                person_id=str(mat["person_id"]),
                action="confirm_owner_keep",
                after={"page_ids": mat.get("page_ids", [])},
            )
        updated = st.update_material(material_id, updates) if updates else st.get_material(material_id, with_pages=True)
    if not updated:
        raise HTTPException(status_code=404, detail="材料不存在")
    return _serialize_material_for_ui(updated)


class LockMaterialReq(BaseModel):
    manual_lock: Any = 2


@router.post("/materials/{material_id}/lock")
async def api_lock_material(material_id: str, req: LockMaterialReq) -> dict[str, Any]:
    bid = _locate_batch_for_material(material_id)
    lv = _lock_str_to_num(req.manual_lock)
    is_locked, lv_str = _lock_num_to_str(lv)
    with BatchStore(bid) as st:
        updated = st.update_material(material_id, {"manual_lock": is_locked, "lock_level": lv_str})
    if not updated:
        raise HTTPException(status_code=404, detail="材料不存在")
    return _serialize_material_for_ui(updated)


class ExcludeMaterialReq(BaseModel):
    reason: str = "人工复核剔除"


@router.post("/materials/{material_id}/exclude")
async def api_exclude_material(material_id: str, req: ExcludeMaterialReq) -> dict[str, Any]:
    bid = _locate_batch_for_material(material_id)
    with BatchStore(bid) as st:
        mat = st.get_material(material_id, with_pages=True)
        if not mat:
            raise HTTPException(status_code=404, detail="材料不存在")
        updated = st.update_material(
            material_id,
            {
                "is_excluded": True,
                "exclude_reason": req.reason,
                "needs_review": False,
                "manual_lock": True,
                "lock_level": "yellow",
            },
        )
        # 移入剔除隔离池时，同步将该材料关联的异人页标记为已确认，并在无剩余未确认异人页时解除整卷错名阻断
        pids = [int(p) for p in (mat.get("page_ids") or [])]
        if pids:
            now = time.time()
            placeholders = ",".join("?" for _ in pids)
            with st._lock:
                st.state_conn.execute(
                    f"UPDATE pages SET foreign_confirmed = 1, updated_at = ? WHERE page_id IN ({placeholders}) AND is_foreign = 1",
                    [now, *pids],
                )
                st.state_conn.commit()
        st.clear_person_mismatch_if_resolved(str(mat["person_id"]))
        updated = st.get_material(material_id, with_pages=True)
    if not updated:
        raise HTTPException(status_code=404, detail="材料不存在")
    return _serialize_material_for_ui(updated)


@router.post("/materials/{material_id}/restore")
async def api_restore_material(material_id: str) -> dict[str, Any]:
    bid = _locate_batch_for_material(material_id)
    with BatchStore(bid) as st:
        updated = st.update_material(
            material_id,
            {
                "is_excluded": False,
                "exclude_reason": None,
                "needs_review": True,
                "manual_lock": True,
                "lock_level": "yellow",
            },
        )
    if not updated:
        raise HTTPException(status_code=404, detail="材料不存在")
    return _serialize_material_for_ui(updated)
