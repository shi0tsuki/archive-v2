# -*- coding: utf-8 -*-
"""V2.0 生产级 GPU RapidOCR 封装（固化 P0 实测全部最优参数与避坑措施）。

固化铁律：
1. 注册 .venv/Lib/site-packages/nvidia/*/bin 到 PATH / add_dll_directory()（防 cuDNN 9.29 子库丢失回退 CPU）；
2. cudnn_conv_algo_search = "HEURISTIC"（避免 "DEFAULT" 慢 5.1 倍）；
3. arena_extend_strategy = "kSameAsRequested" + gpu_mem_limit（防 CUDA Arena 顶爆 8GB 显存）；
4. RapidOCR 3.10.1 惰性加载后硬断言 det/rec 双会话命中 CUDAExecutionProvider；
5. 提供多线程图像解码预取队列，显著提升磁盘 I/O 与 GPU OCR 重叠吞吐。
"""

from __future__ import annotations

import concurrent.futures
import gc
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

import numpy as np

from .layout import load_image_rgb
from .paths import discover_ppv5_mobile_ocr, get_p0_root


def register_nvidia_dll_dirs() -> list[str]:
    added: list[str] = []
    candidates = [
        Path(sys.prefix) / "Lib" / "site-packages" / "nvidia",
        get_p0_root() / ".venv" / "Lib" / "site-packages" / "nvidia",
    ]
    seen: set[str] = set()
    for base in candidates:
        if not base.exists():
            continue
        for bin_dir in sorted(base.glob("*/bin")):
            if not bin_dir.is_dir():
                continue
            s = str(bin_dir.resolve())
            if s in seen:
                continue
            seen.add(s)
            added.append(s)
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(s)
                except OSError:
                    pass
    if added:
        cur = os.environ.get("PATH", "")
        missing = [p for p in added if p.lower() not in cur.lower()]
        if missing:
            os.environ["PATH"] = os.pathsep.join(missing) + os.pathsep + cur
    return added


def preload_cuda_and_verify() -> dict[str, Any]:
    added = register_nvidia_dll_dirs()
    import onnxruntime as ort  # type: ignore

    if hasattr(ort, "preload_dlls"):
        ort.preload_dlls()
    providers = list(ort.get_available_providers())
    return {
        "ort_version": getattr(ort, "__version__", "unknown"),
        "available_providers": providers,
        "has_cuda": "CUDAExecutionProvider" in providers,
        "registered_dll_dirs": added,
    }


def _probe_rapidocr_providers(engine: Any) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    visited: set[int] = set()

    def _walk(obj: Any, path: str, depth: int) -> None:
        if obj is None or depth > 4 or id(obj) in visited:
            return
        visited.add(id(obj))
        gp = getattr(obj, "get_providers", None)
        if callable(gp) and obj.__class__.__name__ == "InferenceSession":
            try:
                found[path] = [str(p) for p in gp()]
            except Exception:
                pass
            return
        for attr in ("text_det", "text_cls", "text_rec", "det_model", "cls_model", "rec_model", "infer", "session", "onnx_session", "_session"):
            if hasattr(obj, attr):
                _walk(getattr(obj, attr, None), f"{path}.{attr}", depth + 1)

    _walk(engine, "rapidocr", 0)
    return found


@dataclass
class OcrPageResult:
    img_w: int
    img_h: int
    elapsed_ms: float
    provider: str
    boxes: list[list[list[float]]]
    texts: list[str]
    scores: list[float]


class ProductionOcrEngine:
    """V2.0 PP-OCRv5 mobile GPU 独占识别引擎。"""

    def __init__(
        self,
        *,
        require_gpu: bool = True,
        use_cls: bool = False,
        cudnn_conv_algo_search: str = "HEURISTIC",
        arena_extend_strategy: str = "kSameAsRequested",
        gpu_mem_limit_mb: int = 3584,
    ) -> None:
        self.require_gpu = require_gpu
        self.provider = "unknown"
        self.session_providers: dict[str, list[str]] = {}
        self._verified = False

        info = preload_cuda_and_verify()
        if require_gpu and not info["has_cuda"]:
            raise RuntimeError(f"CUDAExecutionProvider 不可用: {info['available_providers']}")

        from rapidocr import ModelType, OCRVersion, RapidOCR  # type: ignore

        paths = discover_ppv5_mobile_ocr()
        params: dict[str, Any] = {
            "Global.use_det": True,
            "Global.use_cls": bool(use_cls),
            "Global.use_rec": True,
            "Global.text_score": 0.3,
            "EngineConfig.onnxruntime.use_cuda": bool(require_gpu),
            "EngineConfig.onnxruntime.cuda_ep_cfg.cudnn_conv_algo_search": cudnn_conv_algo_search,
            "EngineConfig.onnxruntime.cuda_ep_cfg.arena_extend_strategy": arena_extend_strategy,
            "EngineConfig.onnxruntime.cuda_ep_cfg.gpu_mem_limit": int(gpu_mem_limit_mb) * 1024 * 1024,
            "Det.ocr_version": OCRVersion.PPOCRV5,
            "Det.model_type": ModelType.MOBILE,
            "Rec.ocr_version": OCRVersion.PPOCRV5,
            "Rec.model_type": ModelType.MOBILE,
        }
        if paths["det"] and paths["det"].is_file():
            params["Det.model_path"] = str(paths["det"])
        if paths["rec"] and paths["rec"].is_file():
            params["Rec.model_path"] = str(paths["rec"])
        if use_cls and paths["cls"] and paths["cls"].is_file():
            params["Cls.model_path"] = str(paths["cls"])

        self._engine = RapidOCR(params=params)

    def _verify_lazy(self) -> None:
        if self._verified:
            return
        found = _probe_rapidocr_providers(self._engine)
        if not found:
            return
        self.session_providers = found
        if self.require_gpu:
            non_cuda = {k: v for k, v in found.items() if "CUDAExecutionProvider" not in v}
            if non_cuda:
                raise RuntimeError(f"RapidOCR 静默回退 CPU！非 CUDA 会话: {non_cuda}")
        self.provider = (
            "CUDAExecutionProvider"
            if all("CUDAExecutionProvider" in v for v in found.values())
            else "CPUExecutionProvider"
        )
        if any("text_det" in k for k in found) and any("text_rec" in k for k in found):
            self._verified = True

    def recognize(self, rgb: np.ndarray) -> OcrPageResult:
        bgr = rgb[:, :, ::-1].copy() if (rgb.ndim == 3 and rgb.shape[2] == 3) else rgb
        h, w = bgr.shape[:2]
        t0 = time.perf_counter()
        out = self._engine(bgr)
        ms = (time.perf_counter() - t0) * 1000.0
        self._verify_lazy()

        boxes: list[list[list[float]]] = []
        texts: list[str] = []
        scores: list[float] = []
        if out is not None and hasattr(out, "boxes") and hasattr(out, "txts"):
            rb = out.boxes if out.boxes is not None else []
            rt = out.txts if out.txts is not None else []
            rs = out.scores if out.scores is not None else [0.0] * len(rt)
            for b, t, s in zip(rb, rt, rs):
                boxes.append([[float(pt[0]), float(pt[1])] for pt in b])
                texts.append(str(t))
                scores.append(float(s))

        return OcrPageResult(
            img_w=int(w),
            img_h=int(h),
            elapsed_ms=ms,
            provider=self.provider,
            boxes=boxes,
            texts=texts,
            scores=scores,
        )

    def close(self) -> None:
        self._engine = None
        gc.collect()

    def __enter__(self) -> "ProductionOcrEngine":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def prefetch_decoded_images(
    items: list[dict[str, Any]],
    *,
    workers: int = 4,
    queue_size: int = 8,
) -> Iterator[tuple[dict[str, Any], Optional[np.ndarray], Optional[str]]]:
    """后台多线程解码图像预取迭代器，重叠 CPU PNG/JPG 解码与 GPU OCR 推理。"""
    q: queue.Queue[Any] = queue.Queue(maxsize=max(1, queue_size))
    sentinel = object()

    def _decode(it: dict[str, Any]) -> tuple[dict[str, Any], Optional[np.ndarray], Optional[str]]:
        try:
            arr = load_image_rgb(Path(it["abs_path"]))
            rot = int(it.get("rotation_deg") or 0)
            if rot in (90, 180, 270):
                k = (360 - rot) // 90
                arr = np.ascontiguousarray(np.rot90(arr, k=k))
            return it, arr, None
        except Exception as exc:
            return it, None, str(exc)

    def _producer() -> None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = [ex.submit(_decode, it) for it in items]
            for fut in futs:
                q.put(fut.result())
        q.put(sentinel)

    t = threading.Thread(target=_producer, daemon=True)
    t.start()
    while True:
        val = q.get()
        if val is sentinel:
            break
        yield val
    t.join(timeout=2.0)
