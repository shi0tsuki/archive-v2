# -*- coding: utf-8 -*-
"""FastAPI 本地离线服务入口（严格仅托管本地零 CDN 静态资源）。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..core.paths import get_paths
from . import routes_batches, routes_clusters, routes_export, routes_review, routes_rules

logger = logging.getLogger("archive_v2.api")


def create_app() -> FastAPI:
    app = FastAPI(
        title="干部人事档案智能整档复核台 V2.0",
        version="2.0.0",
        description="纯离线本地运行 REST + SSE API（严守原图只读）",
    )

    @app.exception_handler(ValueError)
    async def value_error_handler(_req: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(FileNotFoundError)
    async def not_found_handler(_req: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    # 健康检查
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        paths = get_paths()
        web_dir = paths["web"]
        return {
            "status": "ok",
            "version": "2.0.0",
            "offline": True,
            "web_exists": (web_dir / "index.html").is_file(),
            "rules_exists": paths["rules_yaml"].is_file(),
        }

    # 注册全部路由分组
    app.include_router(routes_batches.router)
    app.include_router(routes_review.router)
    app.include_router(routes_clusters.router)
    app.include_router(routes_rules.router)
    app.include_router(routes_export.router)
    app.include_router(routes_export.tools_router)

    # 托管零 CDN 本地静态前端
    web_dir: Path = get_paths()["web"]
    if web_dir.is_dir():
        js_dir = web_dir / "js"
        if js_dir.is_dir():
            app.mount("/js", StaticFiles(directory=str(js_dir)), name="web_js")

        @app.get("/")
        async def serve_index() -> FileResponse:
            return FileResponse(str(web_dir / "index.html"), media_type="text/html; charset=utf-8")

        @app.get("/styles.css")
        async def serve_styles() -> FileResponse:
            return FileResponse(str(web_dir / "styles.css"), media_type="text/css; charset=utf-8")

    return app


app = create_app()
