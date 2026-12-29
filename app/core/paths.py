# -*- coding: utf-8 -*-
"""V2.0 路径解析与 P0 复用资产探测（零硬编码 C:\\ 路径）。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import yaml  # type: ignore


def get_v2_root() -> Path:
    env = os.environ.get("ARCHIVE_V2_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent.parent.parent


def get_p0_root() -> Path:
    env = os.environ.get("ARCHIVE_P0_ROOT")
    if env:
        return Path(env).resolve()
    return (get_v2_root() / "runtime").resolve()


def load_settings(settings_path: Optional[Path] = None) -> dict[str, Any]:
    path = settings_path or (get_v2_root() / "config" / "settings.yaml")
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


def get_paths() -> dict[str, Path]:
    v2 = get_v2_root()
    p0 = get_p0_root()
    return {
        "v2_root": v2,
        "p0_root": p0,
        "config": v2 / "config",
        "rules_yaml": v2 / "config" / "rules_default_2018.yaml",
        "rules_history": v2 / "config" / "rules_history",
        "schema_json": v2 / "config" / "classification.schema.json",
        "settings_yaml": v2 / "config" / "settings.yaml",
        "workspaces": v2 / "workspaces",
        "web": v2 / "web",
        "bin_llama": p0 / "bin" / "llama-cpp",
        "llama_server": p0 / "bin" / "llama-cpp" / "llama-server.exe",
        "models_ocr": p0 / "models" / "ocr",
        "models_embedding": p0 / "models" / "embedding",
        "models_reranker": p0 / "models" / "reranker",
        "models_llm": p0 / "models" / "llm",
        "venv_python": p0 / ".venv" / "Scripts" / "python.exe",
    }


def get_batch_paths(batch_id: str) -> dict[str, Path]:
    base = get_paths()["workspaces"] / batch_id
    return {
        "root": base,
        "state_db": base / "state.db",
        "ocr_blobs_db": base / "ocr_blobs.db",
        "thumbs": base / "thumbs",
        "logs": base / "logs",
        "exports": base / "exports",
    }


def resolve_model_path(kind: str) -> Optional[Path]:
    """探测已锁定的生产模型文件路径。kind: ocr_ppv5_mobile|embedding|reranker|llm_qwen3"""
    paths = get_paths()
    if kind == "embedding":
        p = paths["models_embedding"] / "bge-small-zh-v1.5" / "onnx" / "model.onnx"
        if p.is_file():
            return p
        cands = sorted(paths["models_embedding"].rglob("*.onnx"))
        return cands[0] if cands else None
    if kind == "reranker":
        p = paths["models_reranker"] / "bge-reranker-v2-m3-ONNX" / "onnx" / "model_fp16.onnx"
        if p.is_file():
            return p
        cands = sorted(paths["models_reranker"].rglob("*.onnx"))
        return cands[0] if cands else None
    if kind == "llm_qwen3":
        p = paths["models_llm"] / "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"
        if p.is_file():
            return p
        for cand in sorted(paths["models_llm"].rglob("*.gguf")):
            low = cand.name.lower()
            if "qwen3-" in low and "3.5" not in low and "mmproj" not in low:
                return cand
        return None
    if kind == "llama_server":
        p = paths["llama_server"]
        return p if p.is_file() else None
    return None


def discover_ppv5_mobile_ocr() -> dict[str, Optional[Path]]:
    ocr_dir = get_paths()["models_ocr"]
    return {
        "det": ocr_dir / "PP-OCRv5" / "det" / "ch_PP-OCRv5_det_mobile.onnx",
        "rec": ocr_dir / "PP-OCRv5" / "rec" / "ch_PP-OCRv5_rec_mobile.onnx",
        "cls": ocr_dir / "PP-OCRv5" / "cls" / "ch_PP-LCNet_x0_25_textline_ori_cls_mobile.onnx",
    }


def sanitize_batch_dir_name(name: str, max_len: int = 48) -> str:
    """将批次名称清洗为 Windows 安全的目录名/batch_id（空则退回时间戳）。"""
    import re
    import time

    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or ""))
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if cleaned.upper() in reserved:
        cleaned = f"_{cleaned}"
    cleaned = cleaned[:max_len].strip(" ._")
    if not cleaned:
        cleaned = f"batch_{time.strftime('%Y%m%d_%H%M%S')}"
    return cleaned


def normalize_person_folder_name(folder_name: str) -> str:
    """从文件夹名清洗出核心人名，例如 '干部人事档案样本（张三）' -> '张三'。"""
    import re

    m = re.search(r"[（(]([^）)]{2,8})[）)]", folder_name)
    if m:
        candidate = m.group(1).strip()
        if re.fullmatch(r"[\u4e00-\u9fa5·]{2,6}", candidate):
            return candidate
    cleaned = re.sub(
        r"(干部人事档案样本|人事档案|档案样本|样本|测试|扫描件|副本)",
        "",
        folder_name,
    ).strip(" _-（）()")
    return cleaned or folder_name.strip()
