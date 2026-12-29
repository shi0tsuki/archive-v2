#!/usr/bin/env python3
"""
部署向导 / 命令行共用的下载器（仅使用 Python 标准库）。

- 读取 tools/model_sources.json 下载清单，按清单中的 URL 顺序逐个尝试：
  模型优先 ModelScope（魔搭）国内直链，回退 hf-mirror.com；
  llama.cpp 构建包优先 gh-proxy.com 镜像，回退 GitHub 直连。
- 流式下载（1MB 分块），支持 .part 断点续传（HTTP Range，服务器不支持则重下）；
  目标文件已存在且大小 / SHA256 校验通过时直接跳过；下载完成后强制校验 SHA256，
  校验失败删除 .part 并尝试下一个 URL；所有 URL 失败抛出带中文说明的 DownloadError。
- 所有缓存与临时文件均落在 runtime 目录下，不写入系统盘用户目录。
- 本模块同时供 GUI（app.py）、部署流程（core.py）与 CLI（tools/download_models.py）复用。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Sequence

# 下载分块大小：1 MB；计算哈希时分块大小：8 MB
_CHUNK_SIZE = 1024 * 1024
_HASH_CHUNK_SIZE = 8 * 1024 * 1024
# 单次网络读取超时（秒）
_TIMEOUT = 60
# 部分 CDN 会拒绝默认的 Python-urllib User-Agent，这里使用常见浏览器风格标识
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) archive-deploy-wizard/1.0"
# 允许的模型分组（与清单中 models[].group 对应）
MODEL_GROUPS = ("ocr", "embedding", "reranker", "llm")
# llama.cpp 压缩包中仅保留的服务端可执行文件名（其余 .exe 全部跳过）
_LLAMA_KEEP_EXES = {"llama-server.exe"}


class DownloadError(RuntimeError):
    """下载或校验失败时抛出的异常，message 为中文说明。"""


class DownloadCancelled(DownloadError):
    """用户主动取消下载时抛出的异常。"""


# 进度回调签名：progress_cb(已下载字节, 总字节, 当前URL, 目标文件路径)
# 跳过已校验文件时也会回调一次，此时 URL 为空字符串。
ProgressCallback = Callable[[int, int, str, Path], None]
# 文件回调签名：file_cb(当前文件序号(从1开始), 文件总数, 清单条目dict, 目标文件路径)
FileCallback = Callable[[int, int, dict, Path], None]


def _manifest_candidates() -> List[Path]:
    """返回清单文件的候选位置（按优先级）。"""
    candidates: List[Path] = []
    # PyInstaller 单文件运行时的内嵌资源目录
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "model_sources.json")
        candidates.append(Path(meipass) / "tools" / "model_sources.json")
    here = Path(__file__).resolve().parent  # <repo>/tools/deploy_wizard
    tools_dir = here.parent  # <repo>/tools
    repo_root = tools_dir.parent  # <repo>
    candidates.extend([
        repo_root / "tools" / "model_sources.json",
        tools_dir / "model_sources.json",
        here / "model_sources.json",
    ])
    # 去重并保持顺序
    seen = set()
    unique: List[Path] = []
    for p in candidates:
        key = str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def load_manifest(path: Optional[Path] = None) -> dict:
    """加载下载清单 model_sources.json。

    默认优先级：``sys._MEIPASS/model_sources.json`` → ``<repo>/tools/model_sources.json``
    → 同目录 ``model_sources.json``。显式传入 ``path`` 时只读取该路径。
    """
    if path is not None:
        candidate = Path(path)
        if not candidate.is_file():
            raise FileNotFoundError(f"未找到下载清单文件：{candidate}")
        candidates = [candidate]
    else:
        candidates = _manifest_candidates()

    for candidate in candidates:
        if candidate.is_file():
            try:
                with candidate.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except json.JSONDecodeError as exc:
                raise DownloadError(f"下载清单 JSON 解析失败：{candidate}（{exc}）") from exc
            if not isinstance(data, dict):
                raise DownloadError(f"下载清单格式错误（顶层应为 JSON 对象）：{candidate}")
            if not isinstance(data.get("models"), list):
                raise DownloadError(f"下载清单缺少 models 列表：{candidate}")
            return data

    searched = "\n  - ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"未找到下载清单 model_sources.json，已查找：\n  - {searched}")


def sha256_file(path: Path) -> str:
    """计算文件的 SHA256（小写十六进制字符串）。"""
    p = Path(path)
    digest = hashlib.sha256()
    with p.open("rb") as f:
        while True:
            chunk = f.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def verify_file(path: Path, size: Optional[int], sha256: Optional[str]) -> bool:
    """校验文件是否存在且大小 / SHA256 与清单一致。

    - ``size`` 不为 None 时先比较字节数（避免不必要的整文件哈希）；
    - ``sha256`` 不为空时比较 SHA256（大小写不敏感）；
    - 两者均为 None 时仅检查文件是否存在。
    """
    p = Path(path)
    if not p.is_file():
        return False
    try:
        if size is not None and p.stat().st_size != int(size):
            return False
        if sha256:
            expected = str(sha256).strip().lower()
            if not expected:
                return True
            return sha256_file(p) == expected
        return True
    except OSError:
        return False


def _is_cancelled(cancel_event: Any) -> bool:
    """判断取消事件是否已触发（兼容 threading.Event 等带 is_set() 的对象）。"""
    return cancel_event is not None and bool(cancel_event.is_set())


def _check_cancelled(cancel_event: Any) -> None:
    if _is_cancelled(cancel_event):
        raise DownloadCancelled("下载已取消")


def _is_paused(pause_event: Any) -> bool:
    """判断暂停事件是否处于暂停状态（兼容 threading.Event 等带 is_set() 的对象）。"""
    return pause_event is not None and bool(pause_event.is_set())


def _wait_if_paused(pause_event: Any, cancel_event: Any) -> None:
    """暂停时阻塞等待：每 0.1 秒检查一次取消事件，恢复后立即返回。"""
    while _is_paused(pause_event):
        _check_cancelled(cancel_event)
        time.sleep(0.1)
    _check_cancelled(cancel_event)


def _emit_progress(
    progress_cb: Optional[ProgressCallback],
    downloaded: int,
    total: int,
    url: str,
    dest: Path,
) -> None:
    if progress_cb is not None:
        progress_cb(int(downloaded), int(total or 0), url, dest)


def _normalize_url(url: str) -> str:
    """规范化 URL（去除首尾空白，对非 ASCII 字符做百分号编码，已编码部分保持不变）。"""
    return urllib.parse.quote(str(url).strip(), safe=":/?&=#%+@[]!$'()*;,~")


def _parse_content_range(value: Optional[str]):
    """解析 Content-Range（如 ``bytes 100-200/1000``），返回 (起始字节, 结束字节, 总大小)。

    部分国内镜像（如 ModelScope）响应 Range 请求时返回 HTTP 200 但带有 Content-Range，
    需要依靠该响应头判断服务器是否真正按 Range 返回了片段。解析失败返回 None。
    """
    if not value:
        return None
    try:
        unit, _, rest = value.strip().partition(" ")
        if unit.lower() != "bytes" or not rest:
            return None
        range_part, _, total_part = rest.partition("/")
        start_text, _, end_text = range_part.partition("-")
        if not start_text.strip().isdigit():
            return None
        start = int(start_text.strip())
        end = int(end_text.strip()) if end_text.strip().isdigit() else None
        total_text = total_part.strip()
        total = int(total_text) if total_text.isdigit() else None
        return start, end, total
    except Exception:
        return None


def _download_one_url(
    url: str,
    part: Path,
    dest: Path,
    expected_size: Optional[int],
    expected_sha: Optional[str],
    progress_cb: Optional[ProgressCallback],
    cancel_event: Any,
    pause_event: Any = None,
) -> None:
    """从单个 URL 下载到 .part 文件，成功后校验并替换为目标文件。"""
    _wait_if_paused(pause_event, cancel_event)
    # 检查已有 .part：已完整则直接校验复用；超过预期大小则丢弃
    offset = 0
    if part.is_file():
        part_size = part.stat().st_size
        if expected_size is not None:
            if part_size == expected_size:
                if not expected_sha or sha256_file(part) == expected_sha:
                    part.replace(dest)
                    _emit_progress(progress_cb, part_size, part_size, url, dest)
                    return
                # 完整但哈希不符，丢弃后重下
                part.unlink(missing_ok=True)
                part_size = 0
            elif part_size > expected_size:
                part.unlink(missing_ok=True)
                part_size = 0
        offset = part_size

    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "*/*",
    }
    if offset > 0:
        # 断点续传：请求从已有 part 末尾继续
        headers["Range"] = f"bytes={offset}-"

    request = urllib.request.Request(_normalize_url(url), headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=_TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and offset > 0:
            exc.close()
            # Range 不被满足：若 part 实际已完整且哈希正确则直接复用，否则删除重下
            if expected_sha and part.is_file() and sha256_file(part) == expected_sha:
                part.replace(dest)
                size = part.stat().st_size
                _emit_progress(progress_cb, size, size, url, dest)
                return
            part.unlink(missing_ok=True)
            return _download_one_url(
                url, part, dest, expected_size, expected_sha, progress_cb, cancel_event, pause_event
            )
        raise

    with response:
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if status not in (200, 206):
            raise OSError(f"HTTP 状态码异常：{status}")

        content_length_header = response.headers.get("Content-Length")
        content_length: Optional[int] = None
        if content_length_header and content_length_header.strip().isdigit():
            content_length = int(content_length_header.strip())

        content_range = _parse_content_range(response.headers.get("Content-Range"))
        # 判断服务器是否真正按 Range 返回了片段：
        # - 标准行为：HTTP 206；
        # - 兼容行为：ModelScope 等返回 HTTP 200，但带有起点等于续传偏移的 Content-Range。
        range_honored = False
        if offset > 0:
            if status == 206 and (content_range is None or content_range[0] == offset):
                range_honored = True
            elif content_range is not None and content_range[0] == offset:
                range_honored = True

        if range_honored:
            # 服务器支持 Range，追加写入
            mode = "ab"
            downloaded = offset
            range_total = content_range[2] if content_range is not None else None
            if expected_size is not None:
                total = expected_size
            elif range_total is not None:
                total = range_total
            elif content_length is not None:
                total = offset + content_length
            else:
                total = 0
        else:
            # 服务器忽略 Range（返回完整文件）或首次下载：从头覆盖写入
            mode = "wb"
            offset = 0
            downloaded = 0
            total = expected_size or content_length or 0

        received_this_run = 0
        with part.open(mode) as out:
            while True:
                _wait_if_paused(pause_event, cancel_event)
                chunk = response.read(_CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                received_this_run += len(chunk)
                downloaded += len(chunk)
                _emit_progress(progress_cb, downloaded, total, url, dest)
                _wait_if_paused(pause_event, cancel_event)

    _check_cancelled(cancel_event)

    # 连接被提前截断：保留 .part 供后续续传，并交给下一个 URL 尝试
    if content_length is not None and received_this_run < content_length:
        raise OSError(
            f"连接提前中断：本次仅接收 {received_this_run} / {content_length} 字节"
        )

    actual_size = part.stat().st_size
    if actual_size == 0:
        part.unlink(missing_ok=True)
        raise ValueError("下载得到空文件")

    if expected_size is not None and actual_size != expected_size:
        # 响应完整但大小仍不符（可能下载到了错误页面），删除 .part 后尝试下一个 URL
        part.unlink(missing_ok=True)
        raise ValueError(f"文件大小不一致：期望 {expected_size} 字节，实际 {actual_size} 字节")

    if expected_sha:
        actual_sha = sha256_file(part)
        if actual_sha.lower() != expected_sha.lower():
            # SHA256 校验失败：删除 .part 并尝试下一个 URL
            part.unlink(missing_ok=True)
            raise ValueError(f"SHA256 校验失败：期望 {expected_sha}，实际 {actual_sha}")

    # 校验通过，原子替换为目标文件（进度已在流式读取阶段回调到总量）
    part.replace(dest)


def download_file(
    urls: Sequence[str],
    dest: Path,
    size: Optional[int] = None,
    sha256: Optional[str] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Any = None,
    pause_event: Any = None,
) -> Path:
    """下载单个文件到 ``dest``，支持断点续传、校验与多 URL 回退。

    参数：
      urls        : 按优先级排列的下载地址列表（字符串或可迭代对象）
      dest        : 目标文件路径
      size        : 期望字节大小（可为 None）
      sha256      : 期望 SHA256（可为 None，大小写不敏感）
      progress_cb : ``progress_cb(已下载字节, 总字节, 当前URL, 目标路径)``；
                    已存在且校验通过直接跳过时会回调一次，URL 为空字符串
      cancel_event: 取消事件（``threading.Event`` 等带 ``is_set()`` 的对象）

    返回：目标文件路径 ``dest``。
    所有 URL 均失败或校验不通过时抛出带中文说明的 ``DownloadError``；
    用户取消时抛出 ``DownloadCancelled``（保留 .part 以便下次续传）。
    """
    dest = Path(dest)
    if isinstance(urls, str):
        url_list = [urls]
    else:
        url_list = [str(u) for u in urls if u]
    if not url_list:
        raise DownloadError(f"下载 {dest.name} 失败：清单中未提供任何下载地址")

    expected_size = int(size) if size is not None else None
    expected_sha = str(sha256).strip().lower() if sha256 else None

    dest.parent.mkdir(parents=True, exist_ok=True)

    # 已存在且校验通过：直接跳过
    if dest.is_file() and verify_file(dest, expected_size, expected_sha):
        total = expected_size or dest.stat().st_size
        _emit_progress(progress_cb, total, total, "", dest)
        return dest

    # 已存在但校验失败：删除旧文件后重新下载
    if dest.exists():
        try:
            dest.unlink()
        except OSError as exc:
            raise DownloadError(f"无法删除校验失败的旧文件：{dest}（{exc}）") from exc

    part = dest.with_name(dest.name + ".part")
    if expected_size is not None and part.is_file() and part.stat().st_size > expected_size:
        part.unlink(missing_ok=True)

    errors: List[str] = []
    for url in url_list:
        _wait_if_paused(pause_event, cancel_event)
        try:
            _download_one_url(
                url, part, dest, expected_size, expected_sha, progress_cb, cancel_event, pause_event
            )
            return dest
        except DownloadCancelled:
            raise
        except Exception as exc:  # 当前 URL 失败，记录原因后尝试下一个 URL
            errors.append(f"{url}\n      {exc}")
            continue

    detail = "\n  - ".join(errors)
    raise DownloadError(
        f"下载 {dest} 失败：全部 {len(url_list)} 个下载地址均不可用或校验未通过。\n"
        f"  - {detail}"
    )


def _safe_join(root: Path, relative: str) -> Path:
    """把清单中的相对路径安全地拼接到根目录下，拒绝绝对路径与 ``..`` 穿越。"""
    raw = str(relative).replace("\\", "/")
    rel = Path(raw)
    if not raw or rel.is_absolute() or ".." in rel.parts:
        raise DownloadError(f"清单中的目标路径不合法：{relative!r}")
    root_resolved = Path(root).resolve()
    dest = (root_resolved / rel).resolve()
    try:
        dest.relative_to(root_resolved)
    except ValueError as exc:
        raise DownloadError(f"清单中的目标路径超出运行时目录：{relative!r}") from exc
    return dest


def _model_group(entry: dict) -> str:
    """获取模型条目所属分组（优先使用 group 字段，否则按 target 路径推导）。"""
    group = entry.get("group")
    if group:
        return str(group).lower()
    target = str(entry.get("target") or "").replace("\\", "/")
    parts = [p for p in target.split("/") if p]
    if len(parts) >= 2 and parts[0] == "models":
        return parts[1].lower()
    return ""


def _should_keep_llama_file(name: str) -> bool:
    """判断 llama.cpp 压缩包内文件是否保留：仅 llama-server.exe、全部 .dll 与许可/说明文本。"""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    low = base.lower()
    if low.endswith(".dll"):
        return True
    if low in _LLAMA_KEEP_EXES:
        return True
    if low.startswith("license") or low.startswith("readme"):
        return True
    return False


def ensure_llama_zip(
    runtime_root: Path,
    manifest: Optional[dict] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Any = None,
    pause_event: Any = None,
) -> Path:
    """下载并解压 llama.cpp 预编译包。

    流程：按清单下载 zip 到 ``runtime_root/.cache/downloads`` 并校验大小 / SHA256，
    再解压到 ``runtime_root/bin/llama-cpp``。zip 内可能存在的顶层目录会被扁平化；
    仅保留 ``llama-server.exe``、全部 ``.dll`` 以及 ``LICENSE*`` / ``README*`` 文件，
    跳过 ``llama-cli.exe``、``llama-bench.exe``、``llama-connect.exe`` 等其他 exe。
    解压先落到临时目录再合并到目标目录，重复调用幂等。

    可用环境变量 ``DEPLOY_LLAMA_URL`` 覆盖（优先使用）下载地址。

    返回：解压后的目录路径（``runtime_root/bin/llama-cpp``）。
    """
    runtime_root = Path(runtime_root)
    manifest = manifest if manifest is not None else load_manifest()
    spec = manifest.get("llama_cpp")
    if not isinstance(spec, dict):
        raise DownloadError("下载清单缺少 llama_cpp 配置")

    zip_rel = spec.get("target") or ".cache/downloads/llama-b13604-bin-win-cuda-12.4-x64.zip"
    extract_rel = spec.get("extract_to") or "bin/llama-cpp"
    zip_path = _safe_join(runtime_root, zip_rel)
    extract_to = _safe_join(runtime_root, extract_rel)

    urls = [str(u) for u in (spec.get("urls") or []) if u]
    override = os.environ.get("DEPLOY_LLAMA_URL", "").strip()
    if override:
        urls = [override] + [u for u in urls if u != override]

    zip_path = download_file(
        urls,
        zip_path,
        size=spec.get("size"),
        sha256=spec.get("sha256"),
        progress_cb=progress_cb,
        cancel_event=cancel_event,
        pause_event=pause_event,
    )

    _wait_if_paused(pause_event, cancel_event)
    # 解压到临时目录（与目标目录同盘），完成后逐个合并，保证重复调用幂等
    extract_to.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="llama_extract_", dir=str(extract_to.parent)))
    try:
        kept = {}
        try:
            with zipfile.ZipFile(zip_path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename.replace("\\", "/")
                    if name.endswith("/") or not _should_keep_llama_file(name):
                        continue
                    # 扁平化：只取最终文件名，忽略 zip 内顶层目录（也避免路径穿越）
                    base = name.rsplit("/", 1)[-1]
                    if not base or base in kept:
                        continue
                    kept[base] = info
                if not kept:
                    raise DownloadError(
                        f"llama.cpp 压缩包 {zip_path} 中未找到 llama-server.exe / DLL / 许可文件"
                    )
                for base, info in kept.items():
                    target_tmp = temp_dir / base
                    with zf.open(info) as src, target_tmp.open("wb") as dst:
                        shutil.copyfileobj(src, dst, length=_CHUNK_SIZE)
        except zipfile.BadZipFile as exc:
            raise DownloadError(f"llama.cpp 压缩包损坏，无法解压：{zip_path}（{exc}）") from exc

        extract_to.mkdir(parents=True, exist_ok=True)
        for item in temp_dir.iterdir():
            if item.is_file():
                os.replace(item, extract_to / item.name)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    server_exe = extract_to / "llama-server.exe"
    if not server_exe.is_file():
        raise DownloadError(f"llama.cpp 解压后未找到 llama-server.exe：{extract_to}")
    return extract_to


def ensure_models(
    runtime_root: Path,
    manifest: Optional[dict] = None,
    only: Optional[Iterable[str]] = None,
    progress_cb: Optional[ProgressCallback] = None,
    file_cb: Optional[FileCallback] = None,
    cancel_event: Any = None,
    pause_event: Any = None,
) -> List[Path]:
    """确保清单中的模型文件存在且校验通过，返回已校验的目标文件路径列表。

    参数：
      runtime_root: 运行时根目录（清单 target 相对于该目录）
      manifest    : 已加载的清单 dict；为 None 时自动调用 load_manifest()
      only        : 分组过滤，可为 ``["ocr", ...]``、单个字符串或 None（全部）；
                    分组可选 ``ocr`` / ``embedding`` / ``reranker`` / ``llm`` / ``all``
      progress_cb : 透传给 download_file 的进度回调
      file_cb     : 文件开始前的回调 ``file_cb(序号(从1开始), 总数, 清单条目, 目标路径)``
    """
    runtime_root = Path(runtime_root)
    manifest = manifest if manifest is not None else load_manifest()
    models = manifest.get("models") or []
    if not isinstance(models, list):
        raise DownloadError("下载清单中的 models 字段应为列表")

    if only is None:
        selected_groups = set(MODEL_GROUPS)
    else:
        if isinstance(only, str):
            only_list = [only]
        else:
            only_list = [str(g) for g in only]
        if not only_list:
            selected_groups = set()
        else:
            selected_groups = set()
            for group in only_list:
                low = str(group).strip().lower()
                if low == "all":
                    selected_groups.update(MODEL_GROUPS)
                elif low in MODEL_GROUPS:
                    selected_groups.add(low)
                else:
                    raise ValueError(
                        f"未知的模型分组：{group}（可选：{', '.join(MODEL_GROUPS)} 或 all）"
                    )

    entries = [e for e in models if isinstance(e, dict) and _model_group(e) in selected_groups]
    total = len(entries)
    results: List[Path] = []
    for index, entry in enumerate(entries, 1):
        _wait_if_paused(pause_event, cancel_event)
        target = entry.get("target")
        if not target:
            raise DownloadError(f"下载清单中的模型条目缺少 target 字段：{entry!r}")
        dest = _safe_join(runtime_root, str(target))
        if file_cb is not None:
            file_cb(index, total, entry, dest)
        download_file(
            entry.get("urls") or [],
            dest,
            size=entry.get("size"),
            sha256=entry.get("sha256"),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )
        results.append(dest)
    return results
