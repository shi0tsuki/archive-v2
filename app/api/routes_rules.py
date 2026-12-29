# -*- coding: utf-8 -*-
"""可视化规则热配置中心 API：读取、校验、保存快照、历史回滚、触发秒级重算。"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any, Optional

import yaml  # type: ignore
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..core.db import BatchStore
from ..core.paths import get_batch_paths, get_paths
from ..core.rules_engine import RulesEngineV2

router = APIRouter(prefix="/api/rules", tags=["rules"])


def _rules_file() -> Path:
    return get_paths()["rules_yaml"]


def _history_dir() -> Path:
    d = get_paths()["rules_history"]
    d.mkdir(parents=True, exist_ok=True)
    return d


def _validate_rules_dict(rules: Any) -> list[str]:
    errs: list[str] = []
    if not isinstance(rules, dict):
        return ["规则根节点必须是字典对象"]
    numbering = rules.get("numbering")
    if numbering is not None and not isinstance(numbering, dict):
        errs.append("numbering 必须是字典")
    elif isinstance(numbering, dict):
        for k in ("default_format", "sub_category_format", "three_level_format"):
            v = numbering.get(k)
            if v is not None and "{cat}" not in str(v):
                errs.append(f"numbering.{k} 应包含 {{cat}} 占位符")
    date_policy = rules.get("date_policy")
    if date_policy is not None and not isinstance(date_policy, dict):
        errs.append("date_policy 必须是字典")
    subcats = rules.get("subcategories")
    if subcats is not None and not isinstance(subcats, dict):
        errs.append("subcategories 必须是字典")
    ok, engine_errs = RulesEngineV2.validate_config_dict(rules)
    if not ok:
        for msg in engine_errs:
            if msg not in errs:
                errs.append(msg)
    return errs


def _fallback_recompute_numbering(st: BatchStore, rules: dict[str, Any]) -> tuple[int, int]:
    """当 pipeline.recompute_batch_rules 尚未就绪时，提供可靠的轻量编号与日期策略重算。"""
    num_cfg = rules.get("numbering") or {}
    fmt_def = str(num_cfg.get("default_format") or "{cat}-{seq}")
    fmt_sub = str(num_cfg.get("sub_category_format") or "{cat}-{sub_idx}-{seq}")
    three_cats = {str(x) for x in (num_cfg.get("three_level_categories") or [])}
    fmt_three = str(num_cfg.get("three_level_format") or "{cat}-{seq}-{page_seq}")
    respect_lock = bool(num_cfg.get("respect_manual_lock", True))

    dp = rules.get("date_policy") or {}
    missing_pos = str(dp.get("missing_date_position") or "end_and_flag")

    persons, _ = st.list_persons(limit=100000)
    updated_cnt = 0
    skipped_locked = 0

    for person in persons:
        mats = st.list_materials(person_id=person["person_id"], include_excluded=False, with_pages=False)
        by_cat: dict[str, list[dict[str, Any]]] = {}
        for m in mats:
            cat = str(m.get("category_no") or "10")
            by_cat.setdefault(cat, []).append(m)

        seq_counter: dict[str, int] = {}
        sort_idx = 1
        for cat in sorted(by_cat.keys(), key=lambda x: int(x) if x.isdigit() else 99):
            group = by_cat[cat]

            def _date_key(m: dict[str, Any]) -> tuple[int, str]:
                d = str(m.get("document_date") or "").strip()
                if not d:
                    return (0 if missing_pos == "start" else 2, "")
                return (1, d)

            group.sort(key=_date_key)
            for m in group:
                if respect_lock and m.get("manual_lock"):
                    skipped_locked += 1
                    sort_idx += 1
                    continue
                sub = m.get("sub_category")
                if sub and "-" in str(sub):
                    sub_idx = str(sub).split("-")[-1]
                    ck = f"{cat}-{sub_idx}"
                    seq_counter[ck] = seq_counter.get(ck, 0) + 1
                    code = fmt_sub.format(cat=cat, sub_idx=sub_idx, seq=seq_counter[ck])
                elif cat in three_cats:
                    seq_counter[cat] = seq_counter.get(cat, 0) + 1
                    code = fmt_three.format(cat=cat, seq=seq_counter[cat], page_seq=1)
                else:
                    seq_counter[cat] = seq_counter.get(cat, 0) + 1
                    code = fmt_def.format(cat=cat, seq=seq_counter[cat])

                updates: dict[str, Any] = {"sort_seq": sort_idx, "archive_code": code}
                if not m.get("document_date") and missing_pos == "end_and_flag":
                    updates["needs_review"] = True
                st.update_material(m["material_id"], updates, actor="rules_recompute")
                updated_cnt += 1
                sort_idx += 1
    return updated_cnt, skipped_locked


@router.get("/current")
async def api_get_current_rules() -> dict[str, Any]:
    path = _rules_file()
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"规则文件不存在：{path}")
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw) or {}
    return {"path": str(path), "rules": data, "yaml_text": raw}


class ValidateRulesReq(BaseModel):
    rules: Optional[dict[str, Any]] = None
    yaml_text: Optional[str] = None


@router.post("/validate")
async def api_validate_rules(req: ValidateRulesReq) -> dict[str, Any]:
    rules_obj = req.rules
    if rules_obj is None and req.yaml_text:
        try:
            rules_obj = yaml.safe_load(req.yaml_text)
        except Exception as exc:
            return {"valid": False, "errors": [f"YAML 语法错误：{exc}"]}
    errs = _validate_rules_dict(rules_obj)
    return {"valid": len(errs) == 0, "errors": errs}


class SaveRulesReq(BaseModel):
    rules: Optional[dict[str, Any]] = None
    yaml_text: Optional[str] = None
    note: str = "Web 热更新"


@router.put("/current")
async def api_save_current_rules(req: SaveRulesReq) -> dict[str, Any]:
    rules_obj = req.rules
    if rules_obj is None and req.yaml_text:
        try:
            rules_obj = yaml.safe_load(req.yaml_text)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"YAML 语法错误：{exc}") from exc
    errs = _validate_rules_dict(rules_obj)
    if errs:
        raise HTTPException(status_code=400, detail="; ".join(errs))

    path = _rules_file()
    backup_name: Optional[str] = None
    if path.is_file():
        stamp = time.strftime("%Y%m%d_%H%M%S")
        backup_name = f"rules_{stamp}.yaml"
        shutil.copy2(path, _history_dir() / backup_name)

    yaml_text = yaml.safe_dump(rules_obj, allow_unicode=True, sort_keys=False)
    path.write_text(yaml_text, encoding="utf-8")
    return {
        "saved": True,
        "backup_file": backup_name,
        "rules": rules_obj,
        "yaml_text": yaml_text,
    }


@router.get("/history")
async def api_rules_history() -> dict[str, Any]:
    hdir = _history_dir()
    files = sorted(hdir.glob("*.yaml"), key=lambda p: p.stat().st_mtime, reverse=True)
    items = [
        {
            "filename": p.name,
            "label": f"{p.name} ({p.stat().st_size} B)",
            "mtime": p.stat().st_mtime,
        }
        for p in files[:50]
    ]
    return {"history": items}


class RollbackReq(BaseModel):
    filename: str


@router.post("/rollback")
async def api_rollback_rules(req: RollbackReq) -> dict[str, Any]:
    safe_name = Path(req.filename).name
    target = _history_dir() / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"未找到历史快照：{safe_name}")
    path = _rules_file()
    if path.is_file():
        stamp = time.strftime("%Y%m%d_%H%M%S")
        shutil.copy2(path, _history_dir() / f"rules_before_rollback_{stamp}.yaml")
    shutil.copy2(target, path)
    raw = path.read_text(encoding="utf-8")
    return {"rolled_back_to": safe_name, "rules": yaml.safe_load(raw) or {}, "yaml_text": raw}


@router.post("/recompute/{batch_id}")
async def api_recompute_batch_rules(batch_id: str) -> dict[str, Any]:
    bp = get_batch_paths(batch_id)
    if not bp["state_db"].is_file():
        raise HTTPException(status_code=404, detail=f"未找到批次：{batch_id}")

    t0 = time.perf_counter()
    # 优先调用 core.pipeline 的完整规则引擎热重算
    try:
        from ..core import pipeline  # type: ignore

        if hasattr(pipeline, "recompute_batch_rules"):
            res = pipeline.recompute_batch_rules(batch_id)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            out = dict(res) if isinstance(res, dict) else {}
            out["updated_materials"] = out.get("updated_materials", out.get("materials_updated", 0))
            out["skipped_locked"] = out.get("skipped_locked", out.get("manual_lock_skipped", 0))
            return {"batch_id": batch_id, "engine": "core.pipeline", "elapsed_ms": elapsed_ms, **out}
    except Exception:
        pass

    # 优雅降级：按当前规则重算编号与排序（严保 manual_lock）
    raw = _rules_file().read_text(encoding="utf-8")
    rules = yaml.safe_load(raw) or {}
    with BatchStore(batch_id) as st:
        updated_cnt, skipped_locked = _fallback_recompute_numbering(st, rules)
        st.log_audit(
            target_type="rules",
            target_id=batch_id,
            action="recompute",
            after={"updated_materials": updated_cnt, "skipped_locked": skipped_locked},
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "batch_id": batch_id,
        "engine": "fallback_numbering",
        "updated_materials": updated_cnt,
        "skipped_locked": skipped_locked,
        "elapsed_ms": elapsed_ms,
    }
