"""部署向导（tools/deploy_wizard）共用模块。

当前包含仅依赖标准库的下载器 downloader，供 GUI（app.py）、部署流程（core.py）
以及命令行脚本（tools/download_models.py）复用。
"""

from .downloader import (
    DownloadCancelled,
    DownloadError,
    ensure_llama_zip,
    ensure_models,
    download_file,
    load_manifest,
    sha256_file,
    verify_file,
)

__all__ = [
    "DownloadCancelled",
    "DownloadError",
    "download_file",
    "ensure_llama_zip",
    "ensure_models",
    "load_manifest",
    "sha256_file",
    "verify_file",
]
