# -*- coding: utf-8 -*-
"""电子归档无损 PDF 导出模块（img2pdf 按份封装 + 旋转页内存转正 + 全局总台账 CSV）。"""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any, Callable, Optional

import img2pdf
from PIL import Image

from app.core.db import BatchStore

from .paper_exporter import (
    CATEGORY_LABELS,
    _check_foreign_gate,
    _collect_person_export_groups,
    _write_csv_bom,
    load_subcategory_name_map,
    sanitize_filename,
)


def _image_to_pdf_bytes_input(src: Path, rotation_deg: int) -> bytes:
    """准备给 img2pdf.convert() 的单页字节流：无旋转且无 Alpha 通道直接原字节直通（零重编码）。"""
    rot = int(rotation_deg or 0) % 360
    if rot == 0:
        with Image.open(src) as img:
            needs_alpha_flatten = img.mode in ("RGBA", "LA", "PA") or (
                img.mode == "P" and "transparency" in img.info
            )
            if not needs_alpha_flatten:
                return src.read_bytes()
            rgb = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            rgb.paste(rgba, mask=rgba.split()[-1])
            buf = io.BytesIO()
            rgb.save(buf, format="PNG", compress_level=3)
            return buf.getvalue()

    with Image.open(src) as img:
        if rot == 90:
            out = img.transpose(Image.Transpose.ROTATE_270)
        elif rot == 180:
            out = img.transpose(Image.Transpose.ROTATE_180)
        elif rot == 270:
            out = img.transpose(Image.Transpose.ROTATE_90)
        else:
            out = img.rotate(-rot, expand=True)
        if out.mode in ("RGBA", "LA", "PA") or (out.mode == "P" and "transparency" in out.info):
            rgb = Image.new("RGB", out.size, (255, 255, 255))
            rgba = out.convert("RGBA")
            rgb.paste(rgba, mask=rgba.split()[-1])
            out = rgb
        buf = io.BytesIO()
        ext = src.suffix.lower()
        if ext in (".jpg", ".jpeg"):
            if out.mode != "RGB":
                out = out.convert("RGB")
            out.save(buf, format="JPEG", quality=95, subsampling=0)
        else:
            out.save(buf, format="PNG", compress_level=3)
        return buf.getvalue()


def export_person_pdf(
    store: BatchStore,
    person_id: str,
    output_root: Path,
    *,
    allow_unconfirmed_foreign: bool = False,
) -> dict[str, Any]:
    """按「人名/十大类目录/编号_题名.pdf」无损封装单人所有正式归档材料。"""
    _check_foreign_gate(
        store,
        person_id=person_id,
        allow_unconfirmed_foreign=allow_unconfirmed_foreign,
    )
    person = store.get_person(person_id)
    if not person:
        raise ValueError(f"未找到人员: {person_id}")

    person_dir_name = sanitize_filename(person["folder_name"], max_len=60)
    person_out = Path(output_root) / "电子归档" / person_dir_name
    person_out.mkdir(parents=True, exist_ok=True)

    formal_mats, excluded_mats, orphan_pages = _collect_person_export_groups(store, person_id)
    sub_name_map = load_subcategory_name_map()
    manifest_rows: list[list[Any]] = []
    pdf_files: list[str] = []
    total_pages = 0
    total_bytes = 0

    for idx, m in enumerate(formal_mats, start=1):
        pages = m.get("pages", [])
        if not pages:
            continue
        cat = str(m.get("category_no") or "")
        cat_dir_name = CATEGORY_LABELS.get(cat, f"98_{sanitize_filename(cat or '未分类', 20)}")
        cat_dir = person_out / cat_dir_name

        code = str(m.get("archive_code") or f"{cat or 'X'}-{idx}")
        sub_cat = str(m.get("sub_category") or "").strip()
        if sub_cat:
            sub_dir_label = f"{sub_cat}_{sub_name_map[sub_cat]}" if sub_cat in sub_name_map else sub_cat
            target_dir = cat_dir / sanitize_filename(sub_dir_label, 40)
        else:
            target_dir = cat_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        title = str(m.get("standard_title") or "未命名材料")
        doc_date = str(m.get("document_date") or "")
        pdf_name = f"{sanitize_filename(code, 20)}_{sanitize_filename(title, 40)}.pdf"
        if doc_date:
            pdf_name = f"{sanitize_filename(code, 20)}_{sanitize_filename(doc_date, 12)}_{sanitize_filename(title, 35)}.pdf"
        pdf_path = target_dir / pdf_name

        inputs: list[bytes] = []
        missing = 0
        for pg in pages:
            src = Path(pg["abs_path"])
            if not src.is_file():
                missing += 1
                continue
            inputs.append(_image_to_pdf_bytes_input(src, int(pg.get("rotation_deg") or 0)))

        if not inputs:
            continue
        pdf_bytes = img2pdf.convert(inputs)
        pdf_path.write_bytes(pdf_bytes)
        pdf_files.append(str(pdf_path))
        total_pages += len(inputs)
        total_bytes += len(pdf_bytes)

        manifest_rows.append([
            person["folder_name"],
            person.get("expected_name", ""),
            code,
            cat,
            sub_cat,
            title,
            doc_date,
            len(inputs),
            missing,
            len(pdf_bytes),
            str(pdf_path.relative_to(Path(output_root) / "电子归档")),
            "是" if m.get("manual_lock") else "否",
            "待复核" if m.get("needs_review") else "正常",
            m.get("source_stage", ""),
        ])

    result = {
        "person_id": person_id,
        "folder_name": person["folder_name"],
        "output_dir": str(person_out),
        "pdf_count": len(pdf_files),
        "page_count": total_pages,
        "total_bytes": total_bytes,
        "excluded_count": len(excluded_mats) + len(orphan_pages),
        "manifest_rows": manifest_rows,
        "pdf_files": pdf_files,
    }
    store.log_audit(
        target_type="export",
        target_id=person_id,
        person_id=person_id,
        action="export_pdf_person",
        after={k: v for k, v in result.items() if k not in ("manifest_rows", "pdf_files")},
    )
    return result


def export_batch_pdf(
    store: BatchStore,
    output_root: Path,
    *,
    allow_unconfirmed_foreign: bool = False,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, Any]:
    """批量导出全批次无损多页 PDF 与全局总台账 archive_manifest.csv。"""
    t0 = time.perf_counter()
    _check_foreign_gate(store, allow_unconfirmed_foreign=allow_unconfirmed_foreign)
    persons, total = store.list_persons(filter_mode="all", limit=1000000)

    all_rows: list[list[Any]] = []
    person_summaries: list[dict[str, Any]] = []
    for idx, p in enumerate(persons, start=1):
        if progress_cb:
            progress_cb(idx, total, p["folder_name"])
        r = export_person_pdf(
            store,
            p["person_id"],
            output_root,
            allow_unconfirmed_foreign=allow_unconfirmed_foreign,
        )
        all_rows.extend(r["manifest_rows"])
        person_summaries.append({k: v for k, v in r.items() if k not in ("manifest_rows", "pdf_files")})

    archive_root = Path(output_root) / "电子归档"
    archive_root.mkdir(parents=True, exist_ok=True)
    manifest_csv = archive_root / "archive_manifest.csv"
    _write_csv_bom(
        manifest_csv,
        [
            "人员文件夹", "档案人名", "档号/编号", "大类号", "二级子目",
            "材料题名", "形成日期", "PDF页数", "缺失页数", "PDF字节数",
            "PDF相对路径", "人工锁定", "复核状态", "判定来源",
        ],
        all_rows,
    )
    summary = {
        "batch_id": store.batch_id,
        "output_root": str(archive_root),
        "manifest_csv": str(manifest_csv),
        "person_count": len(person_summaries),
        "pdf_count": sum(p["pdf_count"] for p in person_summaries),
        "page_count": sum(p["page_count"] for p in person_summaries),
        "total_bytes": sum(p["total_bytes"] for p in person_summaries),
        "elapsed_sec": round(time.perf_counter() - t0, 3),
        "persons": person_summaries,
    }
    store.log_audit(
        target_type="export",
        target_id=store.batch_id,
        action="export_pdf_batch",
        after={k: v for k, v in summary.items() if k != "persons"},
    )
    return summary
