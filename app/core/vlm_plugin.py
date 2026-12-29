# -*- coding: utf-8 -*-
"""阶段 4：视觉大模型（VLM）精准兜底独立插件接口。

当前阶段不内置 VLM 权重，仅预留规范抽象接口与队列打标逻辑；
待客户补采 1–2 份真实物理扫描件（含红章压字/手写签章日期）后按需挂载独立 GPU 独占子进程。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Optional


def should_queue_for_vlm(
    page: dict[str, Any],
    *,
    low_ocr_conf_threshold: float = 0.72,
    high_red_seal_ratio: float = 0.035,
) -> tuple[bool, Optional[str]]:
    """判断是否应将页面打标进 vlm_queued 待视觉兜底队列。"""
    if page.get("is_blank"):
        return False, None
    avg_conf = float(page.get("avg_conf") or 1.0)
    red_ratio = float(page.get("red_seal_ratio") or 0.0)
    low_ratio = float(page.get("low_conf_ratio") or 0.0)
    char_cnt = int(page.get("char_count") or 0)

    if avg_conf < low_ocr_conf_threshold and char_cnt > 0:
        return True, f"low_ocr_conf:{avg_conf:.3f}"
    if red_ratio >= high_red_seal_ratio and low_ratio >= 0.20:
        return True, f"red_seal_occlusion:{red_ratio:.3f}"
    return False, None


class VlmFallbackPlugin(ABC):
    """独立显存独占 VLM 兜底插件抽象基类。"""

    @abstractmethod
    def is_available(self) -> bool:
        """返回 VLM 权重与运行时是否已就绪。"""

    @abstractmethod
    def extract_page_info(self, image_path: Path, ocr_hint: str = "") -> dict[str, Any]:
        """识别单页红章遮挡落款日期、手写签名或复杂图表内容。"""


class PlaceholderVlmPlugin(VlmFallbackPlugin):
    """默认占位实现（物理扫描件补测前保持禁用，队列仅打标供复核台查看）。"""

    def is_available(self) -> bool:
        return False

    def extract_page_info(self, image_path: Path, ocr_hint: str = "") -> dict[str, Any]:
        return {
            "ok": False,
            "plugin": "placeholder",
            "reason": f"VLM 插件尚未挂载权重（待真实物理扫描件补测后启用）: {image_path.name}",
        }
