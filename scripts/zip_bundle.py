# -*- coding: utf-8 -*-
"""干部人事档案智能整档 V2.0 — 高速 ZIP64 离线交付打包引擎。

设计要点：
1. 使用 Python 3.12 标准库 zipfile.ZipFile(..., allowZip64=True)，彻底规避 PowerShell
   Compress-Archive 在 2GB/4GB 大包上的溢出问题；
2. 包内统一包含一层规范顶层目录（默认 `干部人事档案智能整档V2.0/`），客户右键
   “解压到当前文件夹”不会散落一地；
3. 智能分类型压缩：
   - 大体积二进制/模型（>= 8 MB 的 .gguf/.onnx/.dll/.pyd/.exe/.bin 等）使用 ZIP_STORED 零耗时直写；
   - 代码/文本/YAML/HTML/JS/CSS 及 < 8 MB 小文件使用 ZIP_DEFLATED（level=6）；
4. 实时打印进度、耗时、最终字节数及流式 SHA-256。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import zipfile
from pathlib import Path

STORE_THRESHOLD_BYTES = 8 * 1024 * 1024
STORE_EXTENSIONS = {
    ".gguf",
    ".onnx",
    ".dll",
    ".pyd",
    ".exe",
    ".bin",
    ".pt",
    ".pth",
    ".safetensors",
    ".lib",
    ".zip",
    ".7z",
}


def compute_sha256(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().upper()


def should_store(path: Path, size: int) -> bool:
    if size >= STORE_THRESHOLD_BYTES and path.suffix.lower() in STORE_EXTENSIONS:
        return True
    return False


def make_zip_info(arcname: str, st: os.stat_result, compress_type: int) -> zipfile.ZipInfo:
    lt = time.localtime(st.st_mtime)
    if lt.tm_year < 1980:
        dt = (1980, 1, 1, 0, 0, 0)
    else:
        dt = (lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec)
    zi = zipfile.ZipInfo(filename=arcname, date_time=dt)
    zi.compress_type = compress_type
    zi.external_attr = 0o644 << 16
    return zi


def build_zip(
    staging_dir: Path,
    zip_path: Path,
    top_folder: str,
    report_path: Path | None = None,
) -> dict:
    t0 = time.perf_counter()
    staging_dir = staging_dir.resolve()
    zip_path = zip_path.resolve()
    zip_path.parent.mkdir(parents=True, exist_ok=True)

    # 收集待打包文件列表（排序保证可复现顺序）
    entries: list[tuple[Path, str, int]] = []
    total_src_bytes = 0
    for root, dirs, files in os.walk(staging_dir):
        dirs.sort()
        files.sort()
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(staging_dir).as_posix()
            arcname = f"{top_folder}/{rel}"
            sz = fpath.stat().st_size
            entries.append((fpath, arcname, sz))
            total_src_bytes += sz

    total_files = len(entries)
    print(f"[ZIP64] 待打包: {total_files} 文件 | {total_src_bytes / (1024**3):.3f} GB")
    print(f"[ZIP64] 顶层目录: {top_folder}/")
    print(f"[ZIP64] 输出文件: {zip_path}")

    tmp_zip = zip_path.with_suffix(zip_path.suffix + ".tmp")
    if tmp_zip.exists():
        tmp_zip.unlink()

    stored_files = 0
    stored_bytes = 0
    deflated_files = 0
    deflated_bytes = 0
    written_src_bytes = 0
    last_print_t = time.perf_counter()

    with zipfile.ZipFile(
        tmp_zip,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
        allowZip64=True,
    ) as zf:
        for idx, (fpath, arcname, sz) in enumerate(entries, start=1):
            st = fpath.stat()
            use_store = should_store(fpath, sz)
            ctype = zipfile.ZIP_STORED if use_store else zipfile.ZIP_DEFLATED
            zi = make_zip_info(arcname, st, ctype)

            # 按块流式写入，避免大文件一次性读入内存
            with fpath.open("rb") as src, zf.open(zi, "w", force_zip64=(sz >= 2 * 1024 * 1024 * 1024)) as dst:
                while True:
                    chunk = src.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)

            if use_store:
                stored_files += 1
                stored_bytes += sz
            else:
                deflated_files += 1
                deflated_bytes += sz
            written_src_bytes += sz

            now = time.perf_counter()
            if idx == total_files or (now - last_print_t) >= 2.0:
                pct = (written_src_bytes / total_src_bytes * 100.0) if total_src_bytes else 100.0
                elapsed = now - t0
                rate = (written_src_bytes / (1024**2) / elapsed) if elapsed > 0 else 0.0
                print(
                    f"  [进度] {pct:5.1f}% | {idx}/{total_files} 文件 | "
                    f"{written_src_bytes / (1024**3):.2f}/{total_src_bytes / (1024**3):.2f} GB | "
                    f"{rate:.1f} MB/s",
                    flush=True,
                )
                last_print_t = now

    if zip_path.exists():
        zip_path.unlink()
    tmp_zip.rename(zip_path)

    zip_size = zip_path.stat().st_size
    pack_elapsed = time.perf_counter() - t0
    print(f"[ZIP64] 打包写入完成，耗时 {pack_elapsed:.1f}s，正在计算 SHA-256 ...", flush=True)
    sha256 = compute_sha256(zip_path)
    total_elapsed = time.perf_counter() - t0

    report = {
        "zip_path": str(zip_path),
        "top_folder": top_folder,
        "total_files": total_files,
        "source_bytes": total_src_bytes,
        "source_gb": round(total_src_bytes / (1024**3), 3),
        "zip_bytes": zip_size,
        "zip_gb": round(zip_size / (1024**3), 3),
        "ratio_pct": round((zip_size / total_src_bytes * 100.0) if total_src_bytes else 100.0, 2),
        "stored_files": stored_files,
        "stored_gb": round(stored_bytes / (1024**3), 3),
        "deflated_files": deflated_files,
        "deflated_gb": round(deflated_bytes / (1024**3), 3),
        "sha256": sha256,
        "pack_seconds": round(pack_elapsed, 2),
        "total_seconds": round(total_elapsed, 2),
    }

    print(
        f"[ZIP64] 完成! 文件: {zip_path.name} | "
        f"大小: {zip_size / (1024**3):.3f} GB ({zip_size:,} B, 压缩率 {report['ratio_pct']}%) | "
        f"STORED: {stored_files} ({report['stored_gb']} GB) | "
        f"DEFLATED: {deflated_files} ({report['deflated_gb']} GB) | "
        f"总耗时: {total_elapsed:.1f}s"
    )
    print(f"[ZIP64] SHA-256: {sha256}")

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Archive V2.0 ZIP64 offline bundle packer")
    parser.add_argument("--staging", required=True, help="暂存目录路径")
    parser.add_argument("--output", required=True, help="输出 .zip 文件完整路径")
    parser.add_argument("--top-folder", default="干部人事档案智能整档V2.0", help="ZIP 内顶层目录名")
    parser.add_argument("--report", default="", help="可选输出 JSON 报告路径")
    args = parser.parse_args()

    staging = Path(args.staging)
    if not staging.is_dir():
        print(f"[ERROR] 暂存目录不存在: {staging}", file=sys.stderr)
        return 1

    out_zip = Path(args.output)
    report_path = Path(args.report) if args.report else None
    build_zip(staging, out_zip, args.top_folder, report_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
