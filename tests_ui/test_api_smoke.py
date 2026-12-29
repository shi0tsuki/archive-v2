# -*- coding: utf-8 -*-
"""FastAPI 全接口与零 CDN 纯离线 Web 复核台自动化冒烟测试（同进程启停探活）。"""

from __future__ import annotations

import hashlib
import json
import os
import py_compile
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

# 将仓库根目录加入导入路径
V2_ROOT = Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

import numpy as np
from PIL import Image


def check_py_compile() -> list[str]:
    targets = list((V2_ROOT / "app").rglob("*.py")) + list((V2_ROOT / "tests_ui").rglob("*.py"))
    compiled: list[str] = []
    for f in sorted(targets):
        py_compile.compile(str(f), doraise=True)
        compiled.append(str(f.relative_to(V2_ROOT)))
    return compiled


def check_dom_id_match() -> list[str]:
    """扫描 web/js/*.js 中的 getElementById 静态字面量，确认 100% 存在于 web/index.html 或 JS 动态模板声明中。"""
    html_text = (V2_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    known_ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html_text))
    js_files = sorted((V2_ROOT / "web" / "js").glob("*.js"))
    for js_file in js_files:
        js_text = js_file.read_text(encoding="utf-8")
        known_ids.update(re.findall(r'\bid=["\']([^"\'${}]+)["\']', js_text))
    missing: list[str] = []
    get_re = re.compile(r'getElementById\(\s*["\']([^"\']+)["\']\s*\)')
    for js_file in js_files:
        js_text = js_file.read_text(encoding="utf-8")
        for m in get_re.finditer(js_text):
            eid = m.group(1)
            if eid not in known_ids:
                missing.append(f"{js_file.name}: #{eid}")
    return missing


def check_zero_cdn() -> list[str]:
    """扫描 web/ 下全部 HTML/CSS/JS，确认零外部 HTTP/HTTPS CDN/字体/图标链接。"""
    web_dir = V2_ROOT / "web"
    hits: list[str] = []
    url_re = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)
    for f in sorted(web_dir.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in (".html", ".css", ".js"):
            continue
        text = f.read_text(encoding="utf-8")
        for m in url_re.finditer(text):
            url = m.group(0)
            if "127.0.0.1" in url or "localhost" in url:
                continue
            hits.append(f"{f.relative_to(V2_ROOT)}: {url}")
    return hits


def check_js_syntax() -> list[str]:
    """若本机存在 node，则对 web/js/*.js 执行 node --check 语法校验。"""
    node = shutil.which("node")
    if not node:
        return ["[跳过] 未检测到 node"]
    checked: list[str] = []
    for js_file in sorted((V2_ROOT / "web" / "js").glob("*.js")):
        res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            raise RuntimeError(f"JS 语法错误 ({js_file.name}): {res.stderr or res.stdout}")
        checked.append(js_file.name)
    return checked


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_smoke_batch(batch_id: str, raw_dir: Path) -> dict[str, Any]:
    """在独立临时工作区写入合成测试数据（严格只使用临时生成的测试图，绝不触碰原始档案）。"""
    from app.core.db import BatchStore, append_progress_event
    from app.core.paths import get_batch_paths

    person_dir = raw_dir / "测试人员甲"
    person_dir.mkdir(parents=True, exist_ok=True)
    img_paths: list[Path] = []
    for i in range(1, 5):
        p = person_dir / f"page_{i:02d}.png"
        im = Image.new("RGB", (320, 440), color=(240 - i * 10, 240, 235))
        im.save(p)
        img_paths.append(p)

    # 第二个测试人员（用于异人划转验证）
    person2_dir = raw_dir / "李四"
    person2_dir.mkdir(parents=True, exist_ok=True)
    p2_img = person2_dir / "page_01.png"
    Image.new("RGB", (320, 440), color=(225, 235, 245)).save(p2_img)
    img_hashes = {str(p): _sha256_file(p) for p in (*img_paths, p2_img)}

    with BatchStore(batch_id) as st:
        st.create_or_update_batch(
            name="UI冒烟测试临时批次",
            input_root=str(raw_dir),
            mode="incremental",
            status="review",
        )
        st.update_batch_state(status="review", current_stage="ready_for_review")
        pid = st.upsert_person("测试人员甲", "测试人员甲")
        pid2 = st.upsert_person("李四", "李四")

        page_ids: list[int] = []
        for idx, ip in enumerate(img_paths, start=1):
            pg_id = st.upsert_page(
                person_id=pid,
                rel_path=f"测试人员甲/{ip.name}",
                abs_path=str(ip),
                file_bytes=ip.stat().st_size,
                width=320,
                height=440,
                stage_status="classified",
            )
            page_ids.append(pg_id)

        p2_pg_id = st.upsert_page(
            person_id=pid2,
            rel_path=f"李四/{p2_img.name}",
            abs_path=str(p2_img),
            file_bytes=p2_img.stat().st_size,
            width=320,
            height=440,
            stage_status="classified",
        )

        # 标记第 3 页为未确认异人串页（检出李四），以测试 409 导出阻断门禁、确认保留与划转至李四
        st.set_person_foreign_flags(
            pid,
            dominant_name="测试人员甲",
            whole_folder_mismatch=False,
            page_reasons={page_ids[2]: "检测到异人姓名：李四"},
        )

        # 写入 float16 Embedding 供相似簇聚类测试
        rng = np.random.default_rng(42)
        base_vec = rng.normal(size=512).astype(np.float32)
        base_vec /= np.linalg.norm(base_vec)
        v2 = base_vec + 0.05 * rng.normal(size=512).astype(np.float32)
        v2 /= np.linalg.norm(v2)
        st.save_page_embeddings(
            [page_ids[0], page_ids[1], page_ids[2], page_ids[3]],
            np.stack([base_vec, base_vec, v2, v2]),
        )

        st.replace_person_materials(
            pid,
            [
                {
                    "material_id": "m_smoke_1",
                    "sort_seq": 1,
                    "archive_code": "1-1",
                    "category_no": "1",
                    "standard_title": "干部履历表",
                    "document_date": "2020-05-01",
                    "confidence": 0.80,
                    "source_stage": "llm_qwen3",
                    "needs_review": True,
                    "page_ids": [page_ids[0], page_ids[1]],
                },
                {
                    "material_id": "m_smoke_2",
                    "sort_seq": 2,
                    "archive_code": "6-1",
                    "category_no": "6",
                    "standard_title": "入党志愿书",
                    "document_date": "2022-07-01",
                    "confidence": 0.65,
                    "name_conflict": True,
                    "person_name_detected": "李四",
                    "source_stage": "llm_qwen3",
                    "needs_review": True,
                    "follow_status": "suspected",
                    "page_ids": [page_ids[2]],
                },
                {
                    "material_id": "m_smoke_3",
                    "sort_seq": 3,
                    "archive_code": "10-1",
                    "category_no": "10",
                    "standard_title": "待定材料",
                    "document_date": None,
                    "confidence": 0.55,
                    "source_stage": "llm_qwen3",
                    "needs_review": True,
                    "manual_lock": True,
                    "lock_level": "red",
                    "page_ids": [page_ids[3]],
                },
            ],
            respect_manual_lock=False,
        )

        st.replace_person_materials(
            pid2,
            [
                {
                    "material_id": "m_smoke_p2_1",
                    "sort_seq": 1,
                    "archive_code": "1-1",
                    "category_no": "1",
                    "standard_title": "干部履历表",
                    "document_date": "2019-03-01",
                    "confidence": 0.92,
                    "source_stage": "llm_qwen3",
                    "needs_review": False,
                    "page_ids": [p2_pg_id],
                }
            ],
            respect_manual_lock=False,
        )

    # 写入 3 条测试进度事件，用于验证 SSE 增量游标去重
    logs_dir = get_batch_paths(batch_id)["logs"]
    append_progress_event(logs_dir, stage="import", message="导入扫描完成", volume="测试人员甲", file_name="page_01.png", done=1, total=5)
    append_progress_event(logs_dir, stage="ocr", message="OCR 识别完成", volume="测试人员甲", file_name="page_02.png", done=2, total=5)
    append_progress_event(logs_dir, stage="review", level="success", message="全部整理完成！", done=5, total=5)

    return {
        "person_id": pid,
        "person2_id": pid2,
        "page_ids": page_ids,
        "person2_page_id": p2_pg_id,
        "img_hashes": img_hashes,
    }


def _parse_sse_once(text: str) -> dict[str, Any]:
    for line in text.splitlines():
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: ").strip())
    raise AssertionError(f"未在 SSE 响应中找到 data 行: {text[:200]}")


def run_http_smoke() -> dict[str, Any]:
    import httpx
    import uvicorn
    from app.api.server import create_app
    from app.core.paths import get_batch_paths, get_paths

    batch_id = "ui_smoke_test_tmp"
    tmp_dir = Path(tempfile.mkdtemp(prefix="archive_v2_ui_smoke_"))
    custom_out_parent = Path(tempfile.mkdtemp(prefix="archive_v2_custom_exp_"))
    rules_path = get_paths()["rules_yaml"]
    orig_rules_text = rules_path.read_text(encoding="utf-8")
    history_before = set(p.name for p in get_paths()["rules_history"].glob("*.yaml")) if get_paths()["rules_history"].exists() else set()

    app = create_app()
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    results: list[str] = []

    try:
        seed = _seed_smoke_batch(batch_id, tmp_dir)
        pid = seed["person_id"]
        pid2 = seed["person2_id"]
        page_ids = seed["page_ids"]
        img_hashes = seed["img_hashes"]

        thread.start()
        base = f"http://127.0.0.1:{port}"
        last_err = None
        for _ in range(50):
            try:
                r = httpx.get(f"{base}/api/health", timeout=1.0, trust_env=False)
                if r.status_code == 200:
                    break
            except Exception as exc:
                last_err = exc
                time.sleep(0.1)
        else:
            raise RuntimeError(f"uvicorn 未能在 5 秒内就绪 (last_err={last_err!r}, started={server.started})")

        with httpx.Client(base_url=base, timeout=15.0, trust_env=False) as client:
            # 1. 静态资源与首页
            r = client.get("/")
            assert r.status_code == 200 and "干部人事档案智能整档复核台" in r.text, "首页异常"
            assert "batch-complete-banner" in r.text and "stage-current-item" in r.text, "缺少监控横幅/正在处理行"
            assert "modal-transfer-person" in r.text, "缺少转给另一人弹窗"
            assert "btn-expand-all" in r.text and "btn-collapse-all" in r.text, "缺少全部展开/折叠按钮"
            assert "export-output-dir" in r.text and "btn-pick-export-dir" in r.text, "缺少导出目标文件夹选择控件"
            results.append("GET / & Phase 3/4 DOM elements OK")
            for asset in ("/styles.css", "/js/api.js", "/js/app.js", "/js/batches.js", "/js/review.js", "/js/clusters.js", "/js/rules.js", "/js/export.js"):
                ra = client.get(asset)
                assert ra.status_code == 200 and len(ra.text) > 100, f"静态资源异常: {asset}"
            results.append("STATIC assets (8 files) OK")

            # 2. 健康与批次列表/详情/SSE 增量去重与 100% 完成态
            rh = client.get("/api/health").json()
            assert rh["status"] == "ok" and rh["offline"] is True
            rb = client.get("/api/batches").json()
            assert any(b["batch_id"] == batch_id for b in rb["batches"])
            rd = client.get(f"/api/batches/{batch_id}").json()
            assert rd["stats"]["foreign_count"] == 1

            rsse1 = client.get(f"/api/batches/{batch_id}/events?once=true&since_seq=0")
            assert rsse1.status_code == 200
            sse1 = _parse_sse_once(rsse1.text)
            assert sse1["batch_id"] == batch_id and "gpu" in sse1
            assert float(sse1["progress_pct"]) == 100.0, f"预期 progress_pct==100.0，实际 {sse1.get('progress_pct')}"
            assert sse1["completed"] is True, f"预期 completed==True，实际 {sse1.get('completed')}"
            assert sse1["stage_key"] == "review", f"预期 stage_key=='review'，实际 {sse1.get('stage_key')}"
            assert isinstance(sse1["new_logs"], list) and len(sse1["new_logs"]) == 3, f"首次拉取预期 3 条日志，实际 {sse1.get('new_logs')}"
            last_seq = int(sse1["last_seq"])
            assert last_seq >= 3

            rsse2 = client.get(f"/api/batches/{batch_id}/events?once=true&since_seq={last_seq}")
            assert rsse2.status_code == 200
            sse2 = _parse_sse_once(rsse2.text)
            assert sse2["new_logs"] == [], f"二次拉取出现重复日志: {sse2.get('new_logs')}"
            assert int(sse2["last_seq"]) == last_seq
            results.append(f"Batches & SSE dedup (last_seq={last_seq}, pct=100.0%) OK")

            # 3. 人员队列与复核工作区
            rp = client.get(f"/api/batches/{batch_id}/persons?filter=pending").json()
            assert rp["total"] == 1 and rp["items"][0]["foreign_count"] == 1
            rw = client.get(f"/api/persons/{pid}/workspace").json()
            assert len(rw["materials"]) == 3
            results.append("Persons & Workspace OK")

            # 4. 图像流与无损旋转
            ri = client.get(f"/api/pages/{page_ids[0]}/image?batch_id={batch_id}&kind=full")
            assert ri.status_code == 200
            rit = client.get(f"/api/pages/{page_ids[0]}/image?batch_id={batch_id}&kind=thumb&rotation=90")
            assert rit.status_code == 200 and rit.headers.get("content-type", "").startswith("image/")
            rr = client.post(f"/api/pages/{page_ids[0]}/rotate", json={"rotation_deg": 90, "batch_id": batch_id})
            assert rr.status_code == 200 and rr.json()["rotation_deg"] == 90
            results.append("Image stream & rotate OK")

            # 5. 导出门禁（存在未确认异人时必须返回 409）
            rex_blk = client.post(
                f"/api/batches/{batch_id}/export",
                json={"paper": True, "pdf": True, "allow_unconfirmed_foreign": False},
            )
            assert rex_blk.status_code == 409, f"预期 409 阻断，实际 {rex_blk.status_code}"
            results.append("Export foreign gate (409) OK")

            # 6. 拆份、合份、拖拽排页、改类、锁定、剔除/恢复
            rsp = client.post("/api/materials/split", json={"person_id": pid, "page_ids": [str(page_ids[1])]})
            assert rsp.status_code == 200
            new_mid = rsp.json()["right"]["material_id"]
            rmg = client.post("/api/materials/merge", json={"person_id": pid, "material_ids": ["m_smoke_1", new_mid]})
            assert rmg.status_code == 200 and len(rmg.json()["page_ids"]) == 2
            rro = client.post(
                "/api/materials/reorder",
                json={
                    "person_id": pid,
                    "page_ids": [str(page_ids[1])],
                    "target_material_id": "m_smoke_1",
                    "anchor_page_id": str(page_ids[0]),
                    "position": "before",
                },
            )
            assert rro.status_code == 200 and rro.json()["page_ids"][0] == str(page_ids[1])
            rlk = client.post("/api/materials/m_smoke_1/lock", json={"manual_lock": 2})
            assert rlk.status_code == 200 and rlk.json()["manual_lock"] == 2
            rex = client.post("/api/materials/m_smoke_1/exclude", json={"reason": "冒烟测试剔除"})
            assert rex.status_code == 200 and rex.json()["is_excluded"] is True
            rres = client.post("/api/materials/m_smoke_1/restore")
            assert rres.status_code == 200 and rres.json()["is_excluded"] is False
            results.append("Split/Merge/Reorder/Lock/Exclude/Restore OK")

            # 7. 异人逻辑划转 POST /api/materials/transfer（将 m_smoke_2 转给 李四）
            rtr = client.post(
                "/api/materials/transfer",
                json={
                    "batch_id": batch_id,
                    "source_person_id": pid,
                    "target_person_id": pid2,
                    "material_id": "m_smoke_2",
                    "page_id": str(page_ids[2]),
                    "transfer_all_foreign": False,
                },
            )
            assert rtr.status_code == 200, f"划转失败: {rtr.status_code} {rtr.text}"
            tr_json = rtr.json()
            assert tr_json["ok"] is True and tr_json["transferred_pages"] == 1 and tr_json["transferred_materials"] == 1
            # 源人员异人清零、目标人员页数由 1 增至 2
            rw1_after = client.get(f"/api/persons/{pid}/workspace").json()
            rw2_after = client.get(f"/api/persons/{pid2}/workspace").json()
            assert rw1_after["person"]["foreign_count"] == 0, f"源人员异人未清零: {rw1_after['person']}"
            assert sum(len(m.get("pages", [])) for m in rw2_after["materials"]) == 2, "目标人员页数未增加到 2"
            # 导出门禁解除
            rexs = client.get(f"/api/batches/{batch_id}/exports").json()
            assert rexs["unconfirmed_foreign_count"] == 0, f"划转后仍有阻断异人: {rexs}"
            # 验证磁盘物理原图 SHA-256 零改动
            for p_str, old_hash in img_hashes.items():
                assert _sha256_file(Path(p_str)) == old_hash, f"物理原图被修改: {p_str}"
            results.append("Transfer foreign to person (zero raw image change) OK")

            # 8. 相似异常簇聚合与一键批应用（确认跳过红锁件 m_smoke_3）
            client.post("/api/materials/m_smoke_1/lock", json={"manual_lock": 0})
            client.patch("/api/materials/m_smoke_1", json={"needs_review": 1})
            client.patch("/api/materials/m_smoke_3", json={"needs_review": 1})
            rcl = client.get(f"/api/batches/{batch_id}/similar-clusters?threshold=0.70").json()
            assert rcl["total"] >= 1
            cid = rcl["clusters"][0]["cluster_id"]
            rap = client.post(
                f"/api/batches/{batch_id}/similar-clusters/{cid}/apply",
                json={"action": "classify", "category_no": 3},
            )
            assert rap.status_code == 200
            results.append(f"Similar clusters & apply ({rap.json()}) OK")

            # 9. 规则热配置：非法/重复子目拦截（validate=False & PUT 400）+ 新增第 3 类子目 3-1 重算生成 3-1-1
            rcur = client.get("/api/rules/current").json()
            assert "rules" in rcur
            bad_rules = json.loads(json.dumps(rcur["rules"]))
            bad_subcats = bad_rules.setdefault("subcategories", {})
            bad_subcats["3"] = {
                "bad-code": {"name": "非法编码", "keywords": ["测试"]},
                "4-1": {"name": "跨大类重复编码", "keywords": ["重复"]},
                "3-2": {"name": "", "keywords": ["空名称"]},
            }
            rbad_val = client.post("/api/rules/validate", json={"rules": bad_rules}).json()
            assert rbad_val["valid"] is False and len(rbad_val.get("errors") or []) >= 1, f"未拦截非法/重复子目: {rbad_val}"
            rbad_put = client.put("/api/rules/current", json={"rules": bad_rules, "note": "预期被400拦截"})
            assert rbad_put.status_code == 400, f"预期 400 拦截非法/重复子目，实际 {rbad_put.status_code}: {rbad_put.text}"

            rules_mod = json.loads(json.dumps(rcur["rules"]))
            subcats = rules_mod.setdefault("subcategories", {})
            assert "4" in subcats or 4 in subcats, "缺少原第 4 类子目"
            assert "9" in subcats or 9 in subcats, "缺少原第 9 类子目"
            subcats["3"] = {"3-1": {"name": "年度考核", "keywords": ["年度考核", "履历"]}}
            rval = client.post("/api/rules/validate", json={"rules": rules_mod}).json()
            assert rval["valid"] is True, f"含第 3 类子目校验未通过: {rval}"
            rput = client.put("/api/rules/current", json={"rules": rules_mod, "note": "冒烟测试新增第3类子目"})
            assert rput.status_code == 200, f"规则保存失败: {rput.status_code} {rput.text}"
            # 将 m_smoke_1 改为第 3 类并含关键词「年度考核」供规则引擎自动匹配 3-1
            client.patch("/api/materials/m_smoke_1", json={"category_no": 3, "standard_title": "年度考核登记表"})
            rrec = client.post(f"/api/rules/recompute/{batch_id}").json()
            assert rrec["skipped_locked"] >= 1, f"红锁件未被保护：{rrec}"
            assert rrec["engine"] == "core.pipeline", f"预期命中 core.pipeline，实际 {rrec}"
            rw1_rec = client.get(f"/api/persons/{pid}/workspace").json()
            m1_after = next((m for m in rw1_rec["materials"] if m["material_id"] == "m_smoke_1"), None)
            assert m1_after is not None
            assert m1_after.get("sub_category") == "3-1", f"预期自动匹配 3-1，实际 {m1_after}"
            assert m1_after.get("archive_code") == "3-1-1", f"预期档号 3-1-1，实际 {m1_after}"
            rhist = client.get("/api/rules/history").json()
            assert "history" in rhist
            results.append("Rules invalid/dup subcat 400 gate & cat-3 3-1 -> 3-1-1 & red-lock protect OK")

            # 9.5 异人材料移入剔除池后自动确认异人页并解除 409 导出阻断
            from app.core.db import BatchStore as _BS
            with _BS(batch_id) as _st:
                _st.set_person_foreign_flags(
                    pid,
                    dominant_name="测试人员甲",
                    whole_folder_mismatch=True,
                    page_reasons={page_ids[0]: "模拟多页异人", page_ids[1]: "模拟多页异人"},
                )
            rexs_blk2 = client.get(f"/api/batches/{batch_id}/exports").json()
            assert rexs_blk2["unconfirmed_foreign_count"] >= 1, f"预期重新触发异人阻断: {rexs_blk2}"
            rex_mat = client.post("/api/materials/m_smoke_1/exclude", json={"reason": "测试多页异人移入剔除池"})
            assert rex_mat.status_code == 200 and rex_mat.json()["is_excluded"] is True
            rexs_ok2 = client.get(f"/api/batches/{batch_id}/exports").json()
            assert rexs_ok2["unconfirmed_foreign_count"] == 0, f"剔除异人材料后仍未解除导出阻断: {rexs_ok2}"
            rw1_clr = client.get(f"/api/persons/{pid}/workspace").json()
            assert not rw1_clr["person"]["whole_folder_mismatch"], f"剔除后整卷错名标记未解除: {rw1_clr['person']}"
            rres_mat = client.post("/api/materials/m_smoke_1/restore")
            assert rres_mat.status_code == 200 and rres_mat.json()["is_excluded"] is False
            results.append("Exclude foreign material clears 409 export gate & whole_folder_mismatch OK")

            # 10. 异人已划转后，执行真实双轨导出（纸质四表+分层硬链接/旋转图片 + img2pdf 无损多页 PDF+总台账）
            # 10a. 安全防护：故意传入 input_root 内路径必须被 400 拒绝
            rexp_bad_dir = client.post(
                f"/api/batches/{batch_id}/export",
                json={
                    "paper": True,
                    "pdf": True,
                    "allow_unconfirmed_foreign": False,
                    "output_root": str(tmp_dir / "inside_raw_should_block"),
                },
            )
            assert rexp_bad_dir.status_code == 400, f"导出到原始档案文件夹内预期 400，实际 {rexp_bad_dir.status_code}"

            # 10b. 传入独立外部目录，校验按 <output_root>/<安全批次名>/ 落盘与分层图片结构
            custom_out_dir = custom_out_parent / "custom_export_root"
            rexp = client.post(
                f"/api/batches/{batch_id}/export",
                json={
                    "paper": True,
                    "pdf": True,
                    "allow_unconfirmed_foreign": False,
                    "output_root": str(custom_out_dir),
                },
            )
            assert rexp.status_code == 200, f"双轨导出失败: {rexp.status_code} {rexp.text}"
            exp_json = rexp.json()
            assert exp_json["paper"]["person_count"] == 2
            assert exp_json["pdf"]["pdf_count"] >= 2
            assert Path(exp_json["pdf"]["manifest_csv"]).is_file()
            for req_key in ("batch_name", "export_root_dir", "exports_dir", "link_mode_summary", "paper", "pdf"):
                assert req_key in exp_json, f"导出响应缺少字段: {req_key} ({exp_json.keys()})"
            export_root_path = Path(exp_json["export_root_dir"])
            assert export_root_path.is_dir(), f"导出根目录不存在: {export_root_path}"
            assert str(custom_out_dir) in str(export_root_path), f"未按自定义 output_root 落盘: {export_root_path}"

            # 检查排序图片按大类/子目分层，且页码对照表含相对子路径
            person_paper_dir = export_root_path / "排序后档案" / "测试人员甲"
            img_dir = person_paper_dir / "排序图片"
            layered_imgs = [p for p in img_dir.rglob("*") if p.is_file() and p.parent != img_dir]
            assert len(layered_imgs) >= 1, f"排序图片未按大类/子目分层落盘: {list(img_dir.rglob('*'))}"
            map_csv = person_paper_dir / "页码对照表.csv"
            assert map_csv.is_file(), f"缺少页码对照表: {map_csv}"
            map_text = map_csv.read_text(encoding="utf-8-sig")
            assert "/" in map_text or "\\" in map_text, "页码对照表未记录分层相对子路径"

            # 检查 open-dir 安全校验（不存在目录返回 400/404，避免误弹窗口）
            ropen_bad = client.post("/api/export/open-dir", json={"path": str(tmp_dir / "definitely_missing_dir_xyz")})
            assert ropen_bad.status_code in (400, 404), f"open-dir 不存在目录预期 400/404，实际 {ropen_bad.status_code}"

            results.append(
                f"Dual export custom output_root & layered imgs (persons=2, paper_mats={exp_json['paper']['formal_material_count']}, "
                f"pdf_count={exp_json['pdf']['pdf_count']}, layered_imgs={len(layered_imgs)}) OK"
            )

            # 11. Phase 4: POST /api/batches (reuse_if_exists) & DELETE /api/batches/{id}（运行中 409 + 正常删除且原图完好）
            rb_name = "冒烟删除测试批次"
            rc1 = client.post(
                "/api/batches",
                json={"name": rb_name, "input_root": str(tmp_dir), "mode": "incremental", "chunk_size": 10},
            )
            assert rc1.status_code == 200, f"新建批次失败: {rc1.status_code} {rc1.text}"
            del_bid = rc1.json()["batch_id"]
            assert rb_name in del_bid or rc1.json().get("name") == rb_name

            rc_reuse = client.post(
                "/api/batches",
                json={
                    "name": rb_name,
                    "input_root": str(tmp_dir),
                    "mode": "incremental",
                    "chunk_size": 10,
                    "reuse_if_exists": True,
                },
            )
            assert rc_reuse.status_code == 200 and rc_reuse.json()["batch_id"] == del_bid, (
                f"reuse_if_exists 未复用原批次: {rc_reuse.text}"
            )

            # 模拟运行态 -> DELETE 必须返回 409
            from app.core.db import BatchStore as _BS2
            with _BS2(del_bid) as _st2:
                _st2.update_batch_state(status="running", current_stage="ocr")
            rdel_409 = client.delete(f"/api/batches/{del_bid}")
            assert rdel_409.status_code == 409, f"运行中删除预期 409，实际 {rdel_409.status_code} {rdel_409.text}"

            # 恢复 paused -> DELETE 成功且原图 SHA-256 100% 完好
            with _BS2(del_bid) as _st2:
                _st2.update_batch_state(status="paused", current_stage="ocr")
            rdel_ok = client.delete(f"/api/batches/{del_bid}")
            assert rdel_ok.status_code == 200, f"删除批次失败: {rdel_ok.status_code} {rdel_ok.text}"
            assert rdel_ok.json().get("ok") is True and rdel_ok.json().get("deleted_batch_id") == del_bid
            assert not get_batch_paths(del_bid)["root"].exists(), "工作区目录未清除"
            for p_str, old_hash in img_hashes.items():
                assert _sha256_file(Path(p_str)) == old_hash, f"删除批次误触原始图片: {p_str}"
            results.append("Batch reuse_if_exists & DELETE (409 running + ok paused + raw imgs intact) OK")

        return {"status": "PASS", "checks": results}
    finally:
        server.should_exit = True
        if thread.is_alive():
            thread.join(timeout=3.0)
        # 恢复原始 rules_default_2018.yaml 与清理临时历史快照
        rules_path.write_text(orig_rules_text, encoding="utf-8")
        if get_paths()["rules_history"].exists():
            for p in get_paths()["rules_history"].glob("*.yaml"):
                if p.name not in history_before:
                    p.unlink(missing_ok=True)
        # 清理临时批次、临时图片与临时导出目录
        bp = get_batch_paths(batch_id)
        shutil.rmtree(bp["root"], ignore_errors=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        shutil.rmtree(custom_out_parent, ignore_errors=True)


def main() -> int:
    print("=== 1. py_compile 检查 ===")
    compiled = check_py_compile()
    print(f"编译通过 {len(compiled)} 个文件: {compiled}")

    print("=== 2. web/ 零外部 CDN 扫描 ===")
    cdn_hits = check_zero_cdn()
    if cdn_hits:
        print("发现外部链接!", cdn_hits)
        return 1
    print("零外部 HTTP/HTTPS CDN 链接 ✓")

    print("=== 3. web/js/*.js 语法与 DOM ID 匹配检查 ===")
    js_checked = check_js_syntax()
    print(f"JS 语法检查: {js_checked} ✓")
    missing_ids = check_dom_id_match()
    if missing_ids:
        print("发现 HTML 中缺失的 DOM ID!", missing_ids)
        return 1
    print("DOM ID 100% 匹配 ✓")

    print("=== 4. FastAPI 本地同进程启停冒烟测试 ===")
    try:
        res = run_http_smoke()
        for line in res["checks"]:
            print("  ✓", line)
        print("ALL UI/API SMOKE TESTS PASSED ✓")
        return 0
    except ModuleNotFoundError as exc:
        print(f"[等待依赖安装] 缺少依赖：{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
