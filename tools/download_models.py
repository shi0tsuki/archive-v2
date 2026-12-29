#!/usr/bin/env python3
"""
模型与推理引擎统一下载与完整性校验脚本（命令行版）。

- 读取 tools/model_sources.json 下载清单：模型优先使用 ModelScope（魔搭）国内直链，
  回退 hf-mirror.com；llama.cpp 构建包优先 gh-proxy.com 镜像，回退 GitHub 直连。
- 仅依赖 Python 标准库，与部署向导（tools/deploy_wizard/downloader.py）共用下载实现：
  1MB 流式分块 + 进度显示、.part 断点续传（Range）、已存在且校验通过直接跳过、
  下载完成强制校验 SHA256（失败删除 .part 并切换下一个 URL）。
- 默认下载到 <仓库根>/runtime（可用 --runtime-root 指定），llama.cpp 压缩包缓存在
  runtime/.cache/downloads 下，解压到 runtime/bin/llama-cpp（仅保留 llama-server.exe、
  全部 DLL 与 LICENSE/README 文件），不写入系统盘用户目录。
- 不再依赖 modelscope / huggingface_hub SDK；可直接用仓库 runtime venv 运行：
    runtime\\.venv\\Scripts\\python.exe tools\\download_models.py
    runtime\\.venv\\Scripts\\python.exe tools\\download_models.py --only ocr embedding
    runtime\\.venv\\Scripts\\python.exe tools\\download_models.py --only llama
    runtime\\.venv\\Scripts\\python.exe tools\\download_models.py --verify-only --only ocr
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# 直接运行脚本时，把 tools 目录加入模块搜索路径，保证可导入 deploy_wizard 包
TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
MANIFEST_PATH = TOOLS_DIR / "model_sources.json"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from deploy_wizard.downloader import (  # noqa: E402
    DownloadCancelled,
    DownloadError,
    _safe_join,
    _model_group,
    ensure_llama_zip,
    ensure_models,
    load_manifest,
    sha256_file,
    verify_file,
)

# 分组顺序（CLI 输出顺序与此一致）
ALL_GROUPS = ("ocr", "embedding", "reranker", "llm", "llama")


def _format_bytes(num: Optional[int]) -> str:
    """把字节数格式化为易读字符串。"""
    if num is None:
        return "未知大小"
    try:
        value = float(num)
    except (TypeError, ValueError):
        return str(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} TB"


class _ConsoleReporter:
    """控制台进度输出：每个文件一行标题 + 节流刷新的单行进度。"""

    def __init__(self) -> None:
        self._last_emit = 0.0
        self._line_open = False

    def _finish_line(self) -> None:
        if self._line_open:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._line_open = False

    def file_cb(self, index: int, total: int, entry: dict, dest: Path) -> None:
        self._finish_line()
        print(
            f"[{index}/{total}] {entry.get('target')}  ({_format_bytes(entry.get('size'))})",
            flush=True,
        )

    def llama_header(self, spec: dict) -> None:
        self._finish_line()
        print(
            f"[llama.cpp] {spec.get('target')}  ({_format_bytes(spec.get('size'))})",
            flush=True,
        )

    def progress_cb(self, downloaded: int, total: int, url: str, dest: Path) -> None:
        # URL 为空表示本地文件已存在且校验通过，直接跳过
        if not url:
            self._finish_line()
            print("  [跳过] 已存在且大小 / SHA256 校验通过", flush=True)
            return
        now = time.monotonic()
        complete = bool(total) and downloaded >= total
        if not complete and (now - self._last_emit) < 0.3:
            return
        self._last_emit = now
        percent = (downloaded / total * 100.0) if total else 0.0
        line = f"  进度 {percent:5.1f}%  {_format_bytes(downloaded)} / {_format_bytes(total)}"
        if complete:
            self._finish_line()
            print(line, flush=True)
        else:
            sys.stdout.write("\r" + line + "   ")
            sys.stdout.flush()
            self._line_open = True

    def finish(self) -> None:
        self._finish_line()


def _parse_selected(only_values: Sequence[str]) -> List[str]:
    """解析 --only 参数，返回按固定顺序排列的已选分组列表。"""
    if not only_values:
        return list(ALL_GROUPS)
    selected = set()
    for raw in only_values:
        low = str(raw).strip().lower()
        if low == "all":
            return list(ALL_GROUPS)
        if low in ALL_GROUPS:
            selected.add(low)
        else:
            raise ValueError(f"未知分组：{raw}（可选：{' '.join(ALL_GROUPS)} 或 all）")
    return [g for g in ALL_GROUPS if g in selected]


def _filter_models(manifest: dict, groups: Sequence[str]) -> List[dict]:
    group_set = set(groups)
    return [
        e
        for e in (manifest.get("models") or [])
        if isinstance(e, dict) and _model_group(e) in group_set
    ]


def _verify_model_entry(entry: dict, runtime_root: Path) -> Tuple[bool, str]:
    """校验单个模型文件，返回 (是否通过, 说明)。"""
    target = entry.get("target")
    try:
        dest = _safe_join(runtime_root, str(target))
    except DownloadError as exc:
        return False, str(exc)
    if not dest.is_file():
        return False, f"文件不存在：{dest}"
    expected_size = entry.get("size")
    actual_size = dest.stat().st_size
    if expected_size is not None and actual_size != int(expected_size):
        return False, f"大小不符：期望 {expected_size} 字节，实际 {actual_size} 字节"
    expected_sha = entry.get("sha256")
    if expected_sha:
        actual_sha = sha256_file(dest)
        if actual_sha.lower() != str(expected_sha).lower():
            return False, f"SHA256 不符：期望 {expected_sha}，实际 {actual_sha}"
    return True, f"{_format_bytes(actual_size)}"


def _verify_llama(spec: dict, runtime_root: Path) -> List[Tuple[str, bool, str]]:
    """校验 llama.cpp 压缩包与解压结果，返回 [(标签, 是否通过, 说明)]。"""
    results: List[Tuple[str, bool, str]] = []
    zip_rel = str(spec.get("target") or ".cache/downloads/llama-b13604-bin-win-cuda-12.4-x64.zip")
    extract_rel = str(spec.get("extract_to") or "bin/llama-cpp")
    try:
        zip_path = _safe_join(runtime_root, zip_rel)
        extract_dir = _safe_join(runtime_root, extract_rel)
    except DownloadError as exc:
        return [(zip_rel, False, str(exc))]

    if not zip_path.is_file():
        results.append((zip_rel, False, f"文件不存在：{zip_path}"))
    else:
        ok = verify_file(zip_path, spec.get("size"), spec.get("sha256"))
        if ok:
            results.append((zip_rel, True, f"{_format_bytes(zip_path.stat().st_size)}，SHA256 校验通过"))
        else:
            results.append((zip_rel, False, "大小或 SHA256 校验失败"))

    server_exe = extract_dir / "llama-server.exe"
    server_label = f"{extract_rel}/llama-server.exe"
    if server_exe.is_file():
        dll_count = len(list(extract_dir.glob("*.dll")))
        results.append((server_label, True, f"存在（同目录 {dll_count} 个 DLL）"))
    else:
        results.append((server_label, False, f"文件不存在：{server_exe}"))
    return results


def _run_verify(manifest: dict, selected: Sequence[str], runtime_root: Path) -> int:
    print(f"校验运行时文件（runtime_root={runtime_root}）", flush=True)
    passed = 0
    failed = 0

    model_groups = [g for g in selected if g != "llama"]
    model_entries = _filter_models(manifest, model_groups)
    for entry in model_entries:
        target = entry.get("target")
        ok, message = _verify_model_entry(entry, runtime_root)
        if ok:
            passed += 1
            print(f"  [OK]   {target}  ({message})", flush=True)
        else:
            failed += 1
            print(f"  [FAIL] {target}  {message}", flush=True)

    if "llama" in selected:
        spec = manifest.get("llama_cpp")
        if not isinstance(spec, dict):
            failed += 1
            print("  [FAIL] 清单缺少 llama_cpp 配置", flush=True)
        else:
            for label, ok, message in _verify_llama(spec, runtime_root):
                if ok:
                    passed += 1
                    print(f"  [OK]   {label}  ({message})", flush=True)
                else:
                    failed += 1
                    print(f"  [FAIL] {label}  {message}", flush=True)

    print(f"校验完成：通过 {passed} 项，失败 {failed} 项", flush=True)
    return 0 if failed == 0 else 1


def _run_download(manifest: dict, selected: Sequence[str], runtime_root: Path) -> int:
    reporter = _ConsoleReporter()
    downloaded_models: List[Path] = []
    model_groups = [g for g in selected if g != "llama"]

    if model_groups:
        print(
            f"开始下载模型文件（分组：{', '.join(model_groups)}）→ {runtime_root}",
            flush=True,
        )
        downloaded_models = ensure_models(
            runtime_root,
            manifest=manifest,
            only=model_groups,
            progress_cb=reporter.progress_cb,
            file_cb=reporter.file_cb,
        )

    llama_ready = False
    if "llama" in selected:
        spec = manifest.get("llama_cpp")
        if not isinstance(spec, dict):
            raise DownloadError("下载清单缺少 llama_cpp 配置")
        reporter.llama_header(spec)
        ensure_llama_zip(runtime_root, manifest=manifest, progress_cb=reporter.progress_cb)
        llama_ready = True

    reporter.finish()
    print("", flush=True)
    print(f"全部下载并校验通过！运行时目录：{runtime_root}", flush=True)
    print(
        f"  模型文件：{len(downloaded_models)} 个；"
        f"llama.cpp：{'已就绪' if llama_ready else '未选择'}",
        flush=True,
    )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="按 tools/model_sources.json 下载并校验全部模型与 llama.cpp 推理引擎"
    )
    parser.add_argument(
        "--only",
        nargs="+",
        choices=["all", *ALL_GROUPS],
        default=["all"],
        help="只处理指定分组，可多选：ocr embedding reranker llm llama（默认 all 全部）",
    )
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=None,
        help="运行时根目录（默认 <仓库根>/runtime）",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="仅校验本地文件大小与 SHA256，不触发下载",
    )
    args = parser.parse_args(argv)

    runtime_root = (
        args.runtime_root.expanduser().resolve()
        if args.runtime_root is not None
        else (REPO_ROOT / "runtime").resolve()
    )

    reporter = _ConsoleReporter()
    try:
        selected = _parse_selected(args.only)
        manifest = load_manifest(MANIFEST_PATH)
        if args.verify_only:
            return _run_verify(manifest, selected, runtime_root)
        return _run_download(manifest, selected, runtime_root)
    except DownloadCancelled as exc:
        reporter.finish()
        print(f"\n[已取消] {exc}", flush=True)
        return 130
    except KeyboardInterrupt:
        reporter.finish()
        print("\n[已取消] 用户中断下载", flush=True)
        return 130
    except (DownloadError, FileNotFoundError, ValueError) as exc:
        reporter.finish()
        print(f"\n[错误] {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
