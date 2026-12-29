# -*- coding: utf-8 -*-
"""纸质整档导出模块（UTF-8 BOM 四表 CSV + 同盘硬链接/跨盘降级/旋转转正排序图片）。"""

from __future__ import annotations

import csv
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image

from app.core.db import BatchStore

CATEGORY_LABELS: dict[str, str] = {
    "1": "01_履历材料",
    "2": "02_自传材料",
    "3": "03_鉴定考核考察材料",
    "4": "04_学历学位职称培训材料",
    "5": "05_政审材料",
    "6": "06_党团材料",
    "7": "07_奖励材料",
    "8": "08_处分材料",
    "9": "09_工资任免出国代表材料",
    "10": "10_其他材料",
    "EXCLUDE": "99_剔除隔离",
}

_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


class ForeignPageBlockedError(RuntimeError):
    """存在未确认的异人串页或整卷错名时默认阻断导出。"""

    def __init__(self, message: str, *, unconfirmed_count: int, person_ids: list[str]) -> None:
        super().__init__(message)
        self.unconfirmed_count = unconfirmed_count
        self.person_ids = person_ids


def sanitize_filename(text: str, max_len: int = 40) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(text or "")).strip(" ._")
    if not cleaned:
        return "untitled"
    return cleaned[:max_len]


def load_subcategory_name_map() -> dict[str, str]:
    """从当前规则配置读取全部 1–10 类二级子目编码到名称的映射（无 4/9 类硬编码）。"""
    out: dict[str, str] = {}
    try:
        from app.core.rules_engine import RulesEngineV2

        subs = (RulesEngineV2().config.get("subcategories") or {})
        for _, cat_subs in subs.items():
            if not isinstance(cat_subs, dict):
                continue
            for code, meta in cat_subs.items():
                code_s = str(code).strip()
                if not code_s:
                    continue
                if isinstance(meta, dict) and str(meta.get("name") or "").strip():
                    out[code_s] = str(meta["name"]).strip()
    except Exception:
        pass
    return out


def _cat_sort_key(cat: Optional[str]) -> int:
    if cat is None or cat == "":
        return 99
    if str(cat).upper() == "EXCLUDE":
        return 100
    try:
        return int(str(cat))
    except ValueError:
        return 98


def _check_foreign_gate(
    store: BatchStore,
    *,
    person_id: Optional[str] = None,
    allow_unconfirmed_foreign: bool = False,
) -> None:
    if allow_unconfirmed_foreign:
        return
    if person_id:
        person = store.get_person(person_id)
        if not person:
            return
        pages = store.list_pages(person_id=person_id)
        unconf = [p for p in pages if p["is_foreign"] and not p["foreign_confirmed"]]
        if unconf or (person["whole_folder_mismatch"] and not person["foreign_confirmed"]):
            raise ForeignPageBlockedError(
                f"人员【{person['folder_name']}】存在未确认的异人串页/整卷错名（{len(unconf)} 页），"
                "已默认阻断导出。请先在复核台确认，或显式开启允许强制导出。",
                unconfirmed_count=max(len(unconf), 1 if person["whole_folder_mismatch"] else 0),
                person_ids=[person_id],
            )
    else:
        blocked, cnt = store.has_unconfirmed_foreign()
        persons, _ = store.list_persons(filter_mode="foreign", limit=100000)
        unconf_pids = [
            p["person_id"]
            for p in persons
            if (p["foreign_count"] > 0 and not p["foreign_confirmed"])
            or (p["whole_folder_mismatch"] and not p["foreign_confirmed"])
        ]
        if blocked or unconf_pids:
            raise ForeignPageBlockedError(
                f"批次存在 {cnt} 页未确认异人串页（涉及 {len(unconf_pids)} 人），"
                "已默认阻断导出。请先在复核台逐一确认，或显式开启允许强制导出。",
                unconfirmed_count=max(cnt, len(unconf_pids)),
                person_ids=unconf_pids,
            )


def _save_oriented_image(src: Path, dst: Path, rotation_deg: int) -> str:
    """将源图按只读方式输出到 dst；同盘零旋转优先硬链接，跨盘自动 copy2，需旋转时无损转正。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    rot = int(rotation_deg or 0) % 360
    if rot == 0:
        try:
            os.link(src, dst)
            return "hardlink"
        except OSError:
            shutil.copy2(src, dst)
            return "copy"
    # Pillow rotate 为逆时针角度，顺时针 rot 度对应 transpose
    with Image.open(src) as img:
        if rot == 90:
            out = img.transpose(Image.Transpose.ROTATE_270)
        elif rot == 180:
            out = img.transpose(Image.Transpose.ROTATE_180)
        elif rot == 270:
            out = img.transpose(Image.Transpose.ROTATE_90)
        else:
            out = img.rotate(-rot, expand=True)
        save_kwargs: dict[str, Any] = {}
        ext = dst.suffix.lower()
        if ext in (".jpg", ".jpeg"):
            if out.mode in ("RGBA", "P", "LA"):
                out = out.convert("RGB")
            save_kwargs = {"quality": 95, "subsampling": 0}
        out.save(dst, **save_kwargs)
    return f"rotated_{rot}"


def _write_csv_bom(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)


def _collect_person_export_groups(
    store: BatchStore,
    person_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (正式归档材料列表, 剔除材料列表, 未归入任何材料的孤立空白/异常页列表)。"""
    all_mats = store.list_materials(person_id=person_id, include_excluded=True, with_pages=True)
    formal: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    covered_page_ids: set[int] = set()
    for m in all_mats:
        for pid in m.get("page_ids", []):
            covered_page_ids.add(int(pid))
        if m.get("is_excluded") or str(m.get("category_no") or "").upper() == "EXCLUDE":
            excluded.append(m)
        else:
            formal.append(m)

    formal.sort(
        key=lambda m: (
            _cat_sort_key(m.get("category_no")),
            int(m.get("sort_seq") or 0),
            str(m.get("archive_code") or ""),
            str(m.get("material_id") or ""),
        )
    )
    all_pages = store.list_pages(person_id=person_id, include_blank=True)
    orphan_pages = [p for p in all_pages if int(p["page_id"]) not in covered_page_ids]
    return formal, excluded, orphan_pages


def export_person_paper(
    store: BatchStore,
    person_id: str,
    output_root: Path,
    *,
    allow_unconfirmed_foreign: bool = False,
    export_images: bool = True,
) -> dict[str, Any]:
    """导出单个人员的纸质整档四表 CSV（UTF-8 BOM）+ 排序图片目录。"""
    _check_foreign_gate(
        store,
        person_id=person_id,
        allow_unconfirmed_foreign=allow_unconfirmed_foreign,
    )
    person = store.get_person(person_id)
    if not person:
        raise ValueError(f"未找到人员: {person_id}")

    person_dir_name = sanitize_filename(person["folder_name"], max_len=60)
    person_out = Path(output_root) / "排序后档案" / person_dir_name
    img_out_dir = person_out / "排序图片"
    person_out.mkdir(parents=True, exist_ok=True)
    if export_images:
        img_out_dir.mkdir(parents=True, exist_ok=True)

    formal_mats, excluded_mats, orphan_pages = _collect_person_export_groups(store, person_id)
    sub_name_map = load_subcategory_name_map()

    toc_rows: list[list[Any]] = []
    map_rows: list[list[Any]] = []
    task_rows: list[list[Any]] = []
    excl_rows: list[list[Any]] = []

    global_img_seq = 0
    link_stats = {"hardlink": 0, "copy": 0, "rotated": 0, "missing": 0}

    for doc_idx, m in enumerate(formal_mats, start=1):
        pages = m.get("pages", [])
        if not pages:
            continue
        code = str(m.get("archive_code") or f"{m.get('category_no') or 'X'}-{doc_idx}")
        cat = str(m.get("category_no") or "")
        sub_cat = str(m.get("sub_category") or "")
        title = str(m.get("standard_title") or "未命名材料")
        doc_date = str(m.get("document_date") or "")
        start_seq = global_img_seq + 1
        src_names: list[str] = []
        rot_notes: list[str] = []
        foreign_notes: list[str] = []

        cat_dir_name = CATEGORY_LABELS.get(cat, f"98_{sanitize_filename(cat or '未分类', 20)}")
        sub_clean = sub_cat.strip()
        if sub_clean and cat.isdigit() and sub_clean.startswith(f"{cat}-"):
            sub_dir_label = f"{sub_clean}_{sub_name_map[sub_clean]}" if sub_clean in sub_name_map else sub_clean
            rel_sub_dir = Path(cat_dir_name) / sanitize_filename(sub_dir_label, 40)
        else:
            rel_sub_dir = Path(cat_dir_name)
        target_img_dir = img_out_dir / rel_sub_dir

        for page_in_doc, pg in enumerate(pages, start=1):
            global_img_seq += 1
            src = Path(pg["abs_path"])
            src_names.append(src.name)
            ext = src.suffix or ".png"
            dst_name = f"{global_img_seq:04d}_{sanitize_filename(code, 20)}_{sanitize_filename(title, 30)}_p{page_in_doc:02d}{ext}"
            dst_rel = (rel_sub_dir / dst_name).as_posix()
            dst = target_img_dir / dst_name
            rot = int(pg.get("rotation_deg") or 0) % 360
            if rot:
                rot_notes.append(f"p{page_in_doc}:{rot}°")
            if pg.get("is_foreign"):
                foreign_notes.append(
                    f"p{page_in_doc}:{'已确认' if pg.get('foreign_confirmed') else '未确认'}({pg.get('foreign_reason') or '异人'})"
                )
            link_mode = "skipped"
            if export_images:
                if src.is_file():
                    link_mode = _save_oriented_image(src, dst, rot)
                    if link_mode == "hardlink":
                        link_stats["hardlink"] += 1
                    elif link_mode == "copy":
                        link_stats["copy"] += 1
                    else:
                        link_stats["rotated"] += 1
                else:
                    link_mode = "source_missing"
                    link_stats["missing"] += 1
            map_rows.append([
                global_img_seq,
                code,
                cat,
                title,
                page_in_doc,
                pg.get("rel_path", ""),
                src.name,
                dst_rel if export_images else "",
                rot,
                link_mode,
                "是" if pg.get("is_foreign") else "否",
            ])

        end_seq = global_img_seq
        page_range = f"{start_seq}" if start_seq == end_seq else f"{start_seq}-{end_seq}"
        notes: list[str] = []
        if m.get("manual_lock"):
            notes.append("人工锁定")
        if m.get("needs_review"):
            notes.append(f"待复核:{m.get('ambiguous_reason') or '低置信'}")
        if foreign_notes:
            notes.append("异人:" + ";".join(foreign_notes))

        toc_rows.append([
            doc_idx,
            code,
            cat,
            sub_cat,
            title,
            doc_date,
            len(pages),
            page_range,
            " | ".join(notes),
        ])
        cat_display = CATEGORY_LABELS.get(cat, cat)
        if sub_cat:
            sub_label = f"{sub_cat} {sub_name_map[sub_cat]}" if sub_cat in sub_name_map else sub_cat
            cat_display = f"{cat_display} / {sub_label}"
        task_rows.append([
            doc_idx,
            code,
            cat_display,
            title,
            doc_date,
            len(pages),
            page_range,
            " ; ".join(src_names),
            ",".join(rot_notes),
            "是" if m.get("manual_lock") else "否",
            "待复核" if m.get("needs_review") else "正常",
            " | ".join(foreign_notes),
        ])

    # 剔除清单：含已标记剔除的材料 + 未被材料覆盖的孤立空白/异常页
    excl_idx = 0
    for m in excluded_mats:
        for pg in m.get("pages", []):
            excl_idx += 1
            excl_rows.append([
                excl_idx,
                pg.get("rel_path", ""),
                Path(pg.get("abs_path", "")).name,
                m.get("standard_title", ""),
                m.get("exclude_reason") or ("空白废页" if pg.get("is_blank") else "业务剔除"),
                "是" if pg.get("is_blank") else "否",
                "是" if pg.get("is_foreign") else "否",
                "在复核台「剔除隔离池」点击恢复即可重新归档",
            ])
    for pg in orphan_pages:
        excl_idx += 1
        excl_rows.append([
            excl_idx,
            pg.get("rel_path", ""),
            Path(pg.get("abs_path", "")).name,
            "未入册页",
            pg.get("blank_reason") or ("空白废页" if pg.get("is_blank") else "未聚份孤立页"),
            "是" if pg.get("is_blank") else "否",
            "是" if pg.get("is_foreign") else "否",
            "在复核台查看并归入正式材料",
        ])

    toc_csv = person_out / "卷内目录.csv"
    map_csv = person_out / "页码对照表.csv"
    task_csv = person_out / "分拣作业单.csv"
    excl_csv = person_out / "剔除清单.csv"

    _write_csv_bom(
        toc_csv,
        ["序号", "档号/编号", "大类号", "二级子目", "材料题名", "形成日期", "页数", "起止页码", "备注"],
        toc_rows,
    )
    _write_csv_bom(
        map_csv,
        ["目标页序", "档号/编号", "大类号", "材料题名", "份内页码", "原始相对路径", "原始文件名", "排序后文件名", "旋转角度", "生成方式", "异人标记"],
        map_rows,
    )
    _write_csv_bom(
        task_csv,
        ["装订序", "档号/编号", "所属类别", "材料题名", "形成日期", "页数", "新起止页码", "对应原始文件名(按份内序)", "需旋转页", "人工锁定", "复核状态", "异人提示"],
        task_rows,
    )
    _write_csv_bom(
        excl_csv,
        ["序号", "原始相对路径", "原始文件名", "原题名提示", "剔除原因", "是否空白页", "是否异人", "恢复说明"],
        excl_rows,
    )

    result = {
        "person_id": person_id,
        "folder_name": person["folder_name"],
        "output_dir": str(person_out),
        "formal_material_count": len(toc_rows),
        "formal_page_count": global_img_seq,
        "excluded_page_count": excl_idx,
        "link_stats": link_stats,
        "files": {
            "toc_csv": str(toc_csv),
            "map_csv": str(map_csv),
            "task_csv": str(task_csv),
            "excl_csv": str(excl_csv),
            "images_dir": str(img_out_dir) if export_images else None,
        },
    }
    store.log_audit(
        target_type="export",
        target_id=person_id,
        person_id=person_id,
        action="export_paper_person",
        after=result,
    )
    return result


def export_batch_paper(
    store: BatchStore,
    output_root: Path,
    *,
    allow_unconfirmed_foreign: bool = False,
    export_images: bool = True,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, Any]:
    """批量导出全批次所有人员的纸质整档包。"""
    t0 = time.perf_counter()
    _check_foreign_gate(store, allow_unconfirmed_foreign=allow_unconfirmed_foreign)
    persons, total = store.list_persons(filter_mode="all", limit=1000000)
    results: list[dict[str, Any]] = []
    for idx, p in enumerate(persons, start=1):
        if progress_cb:
            progress_cb(idx, total, p["folder_name"])
        results.append(
            export_person_paper(
                store,
                p["person_id"],
                output_root,
                allow_unconfirmed_foreign=allow_unconfirmed_foreign,
                export_images=export_images,
            )
        )
    agg_link_stats = {
        "hardlink": sum(int((r.get("link_stats") or {}).get("hardlink", 0)) for r in results),
        "copy": sum(int((r.get("link_stats") or {}).get("copy", 0)) for r in results),
        "rotated": sum(int((r.get("link_stats") or {}).get("rotated", 0)) for r in results),
        "missing": sum(int((r.get("link_stats") or {}).get("missing", 0)) for r in results),
    }
    summary = {
        "batch_id": store.batch_id,
        "output_root": str(Path(output_root) / "排序后档案"),
        "person_count": len(results),
        "formal_material_count": sum(r["formal_material_count"] for r in results),
        "formal_page_count": sum(r["formal_page_count"] for r in results),
        "excluded_page_count": sum(r["excluded_page_count"] for r in results),
        "link_stats": agg_link_stats,
        "elapsed_sec": round(time.perf_counter() - t0, 3),
        "persons": results,
    }
    store.log_audit(
        target_type="export",
        target_id=store.batch_id,
        action="export_paper_batch",
        after={k: v for k, v in summary.items() if k != "persons"},
    )
    return summary
