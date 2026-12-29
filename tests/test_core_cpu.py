# -*- coding: utf-8 -*-
"""V2.0 核心引擎纯 CPU 单元测试（不加载 GPU、不启动 llama-server、不改动原始档案）。"""

from __future__ import annotations

import copy
import csv
import json
import os
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

V2_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V2_ROOT))

from app.core.db import (
    BatchStore,
    append_progress_event,
    create_batch,
    delete_batch_workspace,
    find_existing_batch,
    read_progress_events_since,
)
from app.core.layout import (
    OcrLine,
    clean_field_label,
    extract_date_candidates,
    extract_subject_names,
    merge_multiline_title,
    normalize_standard_title,
    parse_explicit_page_number,
)
from app.export.paper_exporter import export_person_paper
from app.core.llm_client import build_material_prompt, load_v2_schema, validate_json
from app.core.pipeline import compute_overall_progress
from app.core.reorder import (
    AnonPageInput,
    _looks_like_continuation_or_body,
    assert_no_leakage,
    detect_foreign_pages,
    run_l1_grouping,
    run_l2_attach_untitled,
)
from app.core.rules_engine import RulesEngineV2, build_similar_review_clusters
from app.core.vlm_plugin import PlaceholderVlmPlugin, should_queue_for_vlm


def test_schema_v2() -> None:
    schema = load_v2_schema()
    pat = schema["properties"]["document_date"]["pattern"]
    assert "\\d" not in pat and "[0-9]" in pat, f"Schema pattern 仍有 \\d: {pat}"
    assert schema["properties"]["date_candidates"]["maxItems"] == 12
    sample = {
        "category_no": 9,
        "sub_category": "9-1",
        "is_excluded": False,
        "exclude_reason": None,
        "standard_title": "职工工资变动审批表",
        "document_date": "2022-12-31",
        "date_candidates": [{"date": "2022-12-31", "role": "final_approval", "snippet": "审批"}],
        "person_name_detected": "张三",
        "confidence": 0.96,
        "ambiguous_reason": None,
    }
    ok, err = validate_json(sample, schema)
    assert ok, err
    print("  [PASS] Schema V2 ([0-9] 正则 + maxItems=12)")


def test_db_lifecycle_and_lock() -> None:
    with tempfile.TemporaryDirectory() as td:
        with BatchStore("test_batch", workspace_root=Path(td)) as st:
            st.create_or_update_batch(name="测试批次", input_root=td, mode="incremental")
            pid = st.upsert_person("张三", "张三")
            p1 = st.upsert_page(person_id=pid, rel_path="张三/0001.png", abs_path="a.png", file_bytes=100, width=1000, height=1400)
            p2 = st.upsert_page(person_id=pid, rel_path="张三/0002.png", abs_path="b.png", file_bytes=100, width=1000, height=1400)
            p3 = st.upsert_page(person_id=pid, rel_path="张三/0003.png", abs_path="c.png", file_bytes=100, width=1000, height=1400)
            st.save_page_embeddings([p1, p2], np.array([[1.0, 0.0], [0.99, 0.1]], dtype=np.float32))
            embs = st.load_page_embeddings([p1, p2])
            assert p1 in embs and p2 in embs

            st.replace_person_materials(
                pid,
                [
                    {"material_id": "m1", "page_ids": [p1, p2], "category_no": 2, "standard_title": "自传", "needs_review": True},
                    {"material_id": "m2", "page_ids": [p3], "category_no": 6, "standard_title": "入党申请书", "needs_review": True},
                ],
            )
            left, right = st.split_material("m1", p2)
            assert left["page_ids"] == [p1] and right["page_ids"] == [p2]
            merged = st.merge_materials([left["material_id"], right["material_id"]])
            assert merged["page_ids"] == [p1, p2]
            reord = st.reorder_material_pages(merged["material_id"], [p2, p1])
            assert reord["page_ids"] == [p2, p1] and reord["manual_lock"] is True

            # 跨份移动红线测试
            moved = st.move_pages_to_material([p3], merged["material_id"])
            assert p3 in moved["page_ids"]

            # 相似簇聚类
            st.update_material(merged["material_id"], {"needs_review": True})
            cl = build_similar_review_clusters([merged], embs, similarity_threshold=0.7)
            assert len(cl) == 1
            st.replace_similar_clusters(cl)
            assert len(st.list_similar_clusters("pending")) == 1
            stats = st.get_batch_summary_stats()
            assert stats["page_count"] == 3 and stats["material_count"] == 1
    print("  [PASS] BatchStore 双库 CRUD / 拆合份 / 拖拽 / 锁定 / 相似簇")


def test_l1_year_anchor_separates_cross_year_assessments() -> None:
    """验证 L1 年份锚点能彻底拆分 2019 与 2020 两份同名《年度考核登记表》！"""
    def mk(aid: str, title: str, head: str, tail: str, pno: int | None, tot: int | None, names: tuple[str, ...]) -> AnonPageInput:
        return AnonPageInput(
            anon_id=aid, person_folder_label="李四", width=1588, height=2246, is_blank=False,
            merged_title=title, corner_badges=(), header_text="", footer_text="",
            explicit_page_no=pno, explicit_page_total=tot, detected_names=names,
            table_cols=(0.1,) * 20, full_text=head + "\n" + tail, head_text=head, tail_text=tail,
            line_count=10, char_count=100,
        )

    items = [
        mk("shuf_000", "年度考核登记表", "(2019年度) 考核起止 2019年1月1日—2019年12月31日", "", 1, 2, ("李四",)),
        mk("shuf_001", "年度考核登记表", "(2020年度) 主管领导评语", "2021年1月", 2, 2, ()),
        mk("shuf_002", "年度考核登记表", "(2020年度) 考核起止 2020年1月1日—2020年12月31日", "", 1, 2, ("李四",)),
        mk("shuf_003", "年度考核登记表", "(2019年度) 主管领导评语", "2020年1月", 2, 2, ()),
    ]
    assert_no_leakage(items)
    l1 = run_l1_grouping(items)
    assert len(l1) == 2, f"跨年考核表未拆成 2 份: {l1}"
    sets = [set(c["members"]) for c in l1]
    assert {"shuf_000", "shuf_003"} in sets and {"shuf_001", "shuf_002"} in sets, sets
    print("  [PASS] L1 年份锚点彻底拆分跨年《年度考核登记表》")


def test_rules_and_prompt_and_vlm() -> None:
    rules = RulesEngineV2()
    # 新补规则验证
    for t in ("电费催缴通知单", "湖南增值税普通发票", "邵东市人民医院门诊病历", "干部人事档案目录", "个人简历（草稿）", "出生医学证明"):
        r = rules.score_material(merged_title=t, full_text=t)
        assert r["is_excluded"] and r["category_no"] == "EXCLUDE", (t, r)
    # 防误杀验证
    for t, expect in (
        ("自传", 2), ("奖状", 7), ("学士学位授予证明", 4), ("劳动合同书", 9),
        ("诫勉谈话记录", 8), ("公务员奖励证书", 7), ("干部基本信息审核认定表", 5),
        ("新录用公务员试用期满考核表", 3), ("常住人口登记卡", 1),
    ):
        r = rules.score_material(merged_title=t, full_text=t)
        assert not r["is_excluded"] and r["category_no"] == expect, (t, r)
    # 整份多页首尾拼接截断保护
    p = build_material_prompt("自传", [], ["开头" * 1200, "中间" * 1200, "末页落款2024年3月18日"], max_total_chars=800, head_keep_chars=300, tail_keep_chars=300)
    assert "开头" in p and "末页落款2024年3月18日" in p and "共 3 页" in p
    # 撞号保护
    docs = [
        {"material_id": "a", "category_no": 4, "sub_category": "4-1", "standard_title": "毕业证", "document_date": "2018-06-01"},
        {"material_id": "b", "category_no": 4, "sub_category": "4-1", "standard_title": "学位证", "document_date": "2018-07-01", "manual_lock": True, "archive_code": "4-1-1"},
    ]
    coded = {d["material_id"]: d["archive_code"] for d in rules.sort_and_assign_codes(docs)}
    assert coded == {"b": "4-1-1", "a": "4-1-2"}, coded
    # VLM 占位插件
    plug = PlaceholderVlmPlugin()
    assert plug.is_available() is False
    q, reason = should_queue_for_vlm({"is_blank": False, "avg_conf": 0.60, "char_count": 50})
    assert q and "low_ocr_conf" in str(reason)
    print("  [PASS] RulesV2 新词库/防撞号 + 整份首尾 Prompt + VLM 占位插件")


def test_title_paren_and_divider_pages() -> None:
    # 标题尾部括注（含混用全/半角括号）不误判为续页/正文
    assert _looks_like_continuation_or_body("干部履历表（本表由本人填写，组织人事部门审核)") is False
    assert _looks_like_continuation_or_body("年度考核登记表（2023年度）") is False
    assert _looks_like_continuation_or_body("干部任免审批表(组织人事部门填写，2024年)") is False
    # 普通正文长句仍返回 True
    assert _looks_like_continuation_or_body("本人自参加工作以来，始终坚持认真学习党的理论知识，扎实履职尽责。") is True
    assert _looks_like_continuation_or_body("主管领导评语：该同志工作积极主动，业务能力较强。") is True

    rules = RulesEngineV2()
    # 类目标题分隔页（短文本、无表单字段）判 EXCLUDE
    for div_t in ("自传类材料", "第一类 履历类材料", "会议代表类材料", "第九类 工资任免出国和会议代表类材料", "分类隔页"):
        r = rules.score_material(merged_title=div_t, full_text=div_t)
        assert r["is_excluded"] and r["category_no"] == "EXCLUDE", (div_t, r)
        assert r["exclude_reason"] == "类目标题分隔页，非归档正文", (div_t, r)

    # 正常带正文的短标题「自传」绝不误杀
    zizhuan_body = (
        "自传\n我叫张三，汉族，出生在普通工人家庭。高中毕业后考入大学，"
        "在校期间认真学习专业知识，积极参加社会实践和志愿服务活动，思想上要求进步。"
        "工作以来，我始终严于律己、勤勉敬业，在岗位上不断提升业务能力。"
    )
    rz = rules.score_material(merged_title="自传", full_text=zizhuan_body)
    assert not rz["is_excluded"] and rz["category_no"] == 2, rz
    # 极短纯标题「自传」也不误杀
    rz_short = rules.score_material(merged_title="自传", full_text="自传")
    assert not rz_short["is_excluded"] and rz_short["category_no"] == 2, rz_short
    print("  [PASS] 标题尾括注防误拆 + 类目隔页剔除/正常「自传」零误杀")


def test_custom_cat3_subcategory() -> None:
    rules = RulesEngineV2()
    cfg = copy.deepcopy(rules.config)
    cfg["subcategories"][3] = {
        "3-1": {"name": "年度考核材料", "keywords": ["年度考核登记表", "年度考核"]},
        "3-2": {"name": "试用期考核材料", "keywords": ["试用期满考核"]},
    }
    ok, errs = RulesEngineV2.validate_config_dict(cfg)
    assert ok, errs
    rules.config = cfg

    sc = rules.score_material(merged_title="2023年度考核登记表", full_text="2023年度考核登记表 考核优秀")
    assert sc["category_no"] == 3 and sc["sub_category"] == "3-1", sc

    docs = [
        {"material_id": "c1", "category_no": 3, "sub_category": "3-1", "standard_title": "2023年度考核登记表", "document_date": "2024-01-10"},
        {"material_id": "c2", "category_no": 3, "sub_category": "3-1", "standard_title": "2024年度考核登记表", "document_date": "2025-01-10"},
        {"material_id": "c3", "category_no": 3, "sub_category": "3-2", "standard_title": "试用期满考核表", "document_date": "2022-08-01"},
    ]
    coded = {d["material_id"]: d["archive_code"] for d in rules.sort_and_assign_codes(docs)}
    assert coded == {"c1": "3-1-1", "c2": "3-1-2", "c3": "3-2-1"}, coded

    # 字符串键 "3" 同样兼容校验
    str_cfg = copy.deepcopy(cfg)
    str_cfg["subcategories"]["3"] = str_cfg["subcategories"].pop(3)
    ok_str, errs_str = RulesEngineV2.validate_config_dict(str_cfg)
    assert ok_str, errs_str

    # 非法重复子目校验拦截
    bad_cfg = copy.deepcopy(cfg)
    bad_cfg["subcategories"][4]["3-1"] = {"name": "重复编码", "keywords": []}
    ok_bad, errs_bad = RulesEngineV2.validate_config_dict(bad_cfg)
    assert not ok_bad and any("重复" in e for e in errs_bad), (ok_bad, errs_bad)
    print("  [PASS] 全 1–10 类二级子目打通（第 3 类 3-1 匹配与 3-1-1 编号）")


def test_transfer_to_person_and_progress_events() -> None:
    with tempfile.TemporaryDirectory() as td:
        with BatchStore("test_transfer", workspace_root=Path(td)) as st:
            st.create_or_update_batch(name="转移测试", input_root=td, mode="bulk")
            p_src = st.upsert_person("张三", "张三")
            p_dst = st.upsert_person("李四", "李四")
            pg1 = st.upsert_page(person_id=p_src, rel_path="张三/0001.png", abs_path="s1.png", file_bytes=10)
            pg2 = st.upsert_page(person_id=p_src, rel_path="张三/0002.png", abs_path="s2.png", file_bytes=10)
            pg3 = st.upsert_page(person_id=p_dst, rel_path="李四/0001.png", abs_path="d1.png", file_bytes=10)

            # 标记 pg2 检出李四（异人页）
            with st._lock:
                st.state_conn.execute(
                    "UPDATE pages SET detected_names_json = ?, is_foreign = 1, foreign_confirmed = 0, foreign_reason = '异人' WHERE page_id = ?",
                    (json.dumps(["李四"], ensure_ascii=False), pg2),
                )
                st.state_conn.execute(
                    "UPDATE pages SET detected_names_json = ? WHERE page_id = ?",
                    (json.dumps(["张三"], ensure_ascii=False), pg1),
                )
                st.state_conn.execute(
                    "UPDATE pages SET detected_names_json = ? WHERE page_id = ?",
                    (json.dumps(["李四"], ensure_ascii=False), pg3),
                )
                st.state_conn.commit()
            st.replace_person_materials(
                p_src,
                [{"material_id": "ms1", "page_ids": [pg1, pg2], "category_no": 1, "standard_title": "履历表", "name_conflict": True}],
            )
            st.replace_person_materials(
                p_dst,
                [{"material_id": "md1", "page_ids": [pg3], "category_no": 1, "standard_title": "履历表"}],
            )
            # 单页拆出并划转
            res1 = st.transfer_to_person(p_src, p_dst, material_id="ms1", page_id=pg2)
            assert res1["ok"] and res1["transferred_pages"] == 1 and res1["transferred_materials"] == 1, res1
            src_info = st.get_person(p_src)
            dst_info = st.get_person(p_dst)
            assert src_info["page_count"] == 1 and src_info["foreign_count"] == 0, src_info
            assert dst_info["page_count"] == 2 and dst_info["foreign_count"] == 0, dst_info
            pg2_after = st.get_page(pg2)
            assert pg2_after["person_id"] == p_dst and pg2_after["is_foreign"] is False and pg2_after["foreign_confirmed"] is True

            # 整卷全部异人页划转测试
            p_wrong = st.upsert_person("错名卷", "错名卷")
            pw1 = st.upsert_page(person_id=p_wrong, rel_path="错名卷/0001.png", abs_path="w1.png", file_bytes=10)
            with st._lock:
                st.state_conn.execute(
                    "UPDATE pages SET detected_names_json = ?, is_foreign = 1, foreign_confirmed = 0 WHERE page_id = ?",
                    (json.dumps(["李四"], ensure_ascii=False), pw1),
                )
                st.state_conn.execute("UPDATE persons SET whole_folder_mismatch = 1 WHERE person_id = ?", (p_wrong,))
                st.state_conn.commit()
            st.replace_person_materials(
                p_wrong,
                [{"material_id": "mw1", "page_ids": [pw1], "category_no": 2, "standard_title": "自传", "name_conflict": True}],
            )
            res2 = st.transfer_to_person(p_wrong, p_dst, transfer_all_foreign=True)
            assert res2["ok"] and res2["transferred_pages"] == 1, res2
            assert st.get_person(p_wrong)["whole_folder_mismatch"] is False
            assert st.get_person(p_dst)["page_count"] == 3

            # 进度事件 JSONL 增量游标去重测试
            e1 = append_progress_event(st.logs_dir, stage="stage1_ocr", message="p1", volume="张三", file_name="0001.png", done=1, total=2)
            e2 = append_progress_event(st.logs_dir, stage="stage1_ocr", message="p2", volume="张三", file_name="0002.png", done=2, total=2)
            assert e1["seq"] == 1 and e2["seq"] == 2
            evs0, seq0 = read_progress_events_since(st.logs_dir, last_seq=0, limit=80)
            assert len(evs0) == 2 and seq0 == 2
            evs1, seq1 = read_progress_events_since(st.logs_dir, last_seq=seq0, limit=80)
            assert evs1 == [] and seq1 == 2
            e3 = append_progress_event(st.logs_dir, stage="stage3_llm", message="p3", volume="张三", file_name="0001.png", done=1, total=1)
            evs2, seq2 = read_progress_events_since(st.logs_dir, last_seq=seq1, limit=80)
            assert len(evs2) == 1 and evs2[0]["seq"] == e3["seq"] == 3 and seq2 == 3

            # 总体进度权重测试
            p_ocr = compute_overall_progress("running", "stage1_ocr", {"done": 50, "total": 100})
            assert p_ocr["stage_key"] == "ocr" and p_ocr["progress_pct"] == 25.0 and not p_ocr["completed"]
            p_done = compute_overall_progress("review", "ready_for_review", {})
            assert p_done["stage_key"] == "review" and p_done["progress_pct"] == 100.0 and p_done["completed"]
    print("  [PASS] transfer_to_person 单页/整卷划转 + progress_events.jsonl 增量去重 + 总进度权重")


def test_upsert_page_blank_and_lock() -> None:
    with tempfile.TemporaryDirectory() as td:
        with BatchStore("test_blank_upsert", workspace_root=Path(td)) as st:
            st.create_or_update_batch(name="空白页更新测试", input_root=td, mode="bulk")
            pid = st.upsert_person("张三", "张三")
            pg_id = st.upsert_page(
                person_id=pid,
                rel_path="张三/0001.png",
                abs_path="a.png",
                file_bytes=100,
                width=1000,
                height=1400,
                rotation_deg=0,
                is_blank=False,
                stage_status="imported",
            )
            # 二次更新写入空白页、重复标记、旋转角与完成态
            pg_id2 = st.upsert_page(
                person_id=pid,
                rel_path="张三/0001.png",
                abs_path="a.png",
                file_bytes=100,
                width=1000,
                height=1400,
                rotation_deg=90,
                is_blank=True,
                blank_reason="pure_white_blank",
                is_duplicate=True,
                stage_status="done",
            )
            assert pg_id2 == pg_id
            pg = st.get_page(pg_id)
            assert pg is not None
            assert pg["is_blank"] is True, pg
            assert pg["blank_reason"] == "pure_white_blank", pg
            assert pg["is_duplicate"] is True, pg
            assert pg["rotation_deg"] == 90, pg
            assert pg["stage_status"] == "done", pg

            # 人工锁定后保护 rotation_deg 不被覆盖
            with st._lock:
                st.state_conn.execute("UPDATE pages SET manual_lock = 1, rotation_deg = 270 WHERE page_id = ?", (pg_id,))
                st.state_conn.commit()
            st.upsert_page(
                person_id=pid,
                rel_path="张三/0001.png",
                abs_path="a.png",
                file_bytes=100,
                rotation_deg=0,
                is_blank=True,
                blank_reason="pure_white_blank",
                stage_status="done",
            )
            pg_locked = st.get_page(pg_id)
            assert pg_locked["rotation_deg"] == 270, pg_locked
    print("  [PASS] upsert_page 二次更新 is_blank/blank_reason/is_duplicate/rotation_deg/stage_status 持久化")


def test_layout_subtitle_merge_and_normalize_title() -> None:
    # h_ratio = 0.022 / 0.040 = 0.55，原阈值 0.58 会漏合，新阈值 0.42 应稳定合并
    lines = [
        OcrLine(text="年度考核登记表", score=0.99, x0=0.25, y0=0.06, x1=0.75, y1=0.10),
        OcrLine(text="（2020年度）", score=0.99, x0=0.38, y0=0.11, x1=0.62, y1=0.132),
        OcrLine(text="姓名：李四  单位：示例中学", score=0.98, x0=0.12, y0=0.24, x1=0.85, y1=0.258),
    ]
    merged = merge_multiline_title(lines)
    assert merged == "年度考核登记表（2020年度）", f"未合并年度副标题: {merged}"

    # 正文普通小字（非年度/括注副标题，h_ratio=0.50）不应被误吸进标题
    lines_no_absorb = [
        OcrLine(text="年度考核登记表", score=0.99, x0=0.25, y0=0.06, x1=0.75, y1=0.10),
        OcrLine(text="请如实填写下列各栏内容", score=0.99, x0=0.30, y0=0.11, x1=0.70, y1=0.13),
    ]
    assert merge_multiline_title(lines_no_absorb) == "年度考核登记表"

    # normalize_standard_title：统一全角括号 + 剥离冗长填写说明 + 保留实质副标题 + 年度兜底
    t1 = normalize_standard_title("年度考核登记表(本表由本人填写，组织人事部门审核)", fallback_texts=["考核起止 2021年1月1日—2021年12月31日"])
    assert t1 == "年度考核登记表（2021年度）", t1

    t2 = normalize_standard_title("干部履历表（2023年)")
    assert t2 == "干部履历表（2023年）", t2

    t3 = normalize_standard_title("年度考核登记表（2019年)", fallback_texts=[])
    assert t3 == "年度考核登记表（2019年度）", t3

    t4 = normalize_standard_title("毕业证书（示例大学）（复印件与原件核对一致）")
    assert t4 == "毕业证书（示例大学）", t4

    t5 = normalize_standard_title("2022年度考核登记表", fallback_texts=["2022年度考核登记表"])
    assert t5 == "2022年度考核登记表", t5

    # score_material 接入 normalize_standard_title
    rules = RulesEngineV2()
    sc = rules.score_material(
        merged_title="年度考核登记表(本表由本人填写)",
        full_text="年度考核登记表\n2020年度\n考核结果：优秀",
    )
    assert sc["standard_title"] == "年度考核登记表（2020年度）", sc
    print("  [PASS] layout h_ratio=0.55 年度副标题合并 + normalize_standard_title 规范化")


def test_sanitize_sub_category_anti_cross_cat() -> None:
    rules = RulesEngineV2()
    assert rules.sanitize_sub_category(6, "4-1") is None
    assert rules.sanitize_sub_category(5, "4-1") is None
    assert rules.sanitize_sub_category(8, "4-1") is None
    assert rules.sanitize_sub_category(4, "4-1") == "4-1"
    assert rules.sanitize_sub_category("4", "4-4") == "4-4"
    assert rules.sanitize_sub_category(4, "4-99") is None
    assert rules.sanitize_sub_category("EXCLUDE", "4-1") is None

    docs = [
        {"material_id": "d5", "category_no": 5, "sub_category": "4-1", "standard_title": "政审材料", "document_date": "2020-01-01"},
        {"material_id": "d6", "category_no": 6, "sub_category": "4-1", "standard_title": "入党申请书", "document_date": "2020-02-01"},
        {"material_id": "d8", "category_no": 8, "sub_category": "4-1", "standard_title": "诫勉谈话记录", "document_date": "2020-03-01"},
        {"material_id": "d4", "category_no": 4, "sub_category": "4-1", "standard_title": "毕业证", "document_date": "2018-06-01"},
    ]
    res = {d["material_id"]: d for d in rules.sort_and_assign_codes(docs)}
    assert res["d5"]["archive_code"] == "5-1" and res["d5"]["sub_category"] is None, res["d5"]
    assert res["d6"]["archive_code"] == "6-1" and res["d6"]["sub_category"] is None, res["d6"]
    assert res["d8"]["archive_code"] == "8-1" and res["d8"]["sub_category"] is None, res["d8"]
    assert res["d4"]["archive_code"] == "4-1-1" and res["d4"]["sub_category"] == "4-1", res["d4"]
    print("  [PASS] sanitize_sub_category 与 sort_and_assign_codes 防跨类串号")


def test_batch_naming_and_safe_delete() -> None:
    with tempfile.TemporaryDirectory() as td:
        fake_v2 = Path(td) / "v2_root"
        src_dir = Path(td) / "原始样本只读目录"
        src_dir.mkdir(parents=True, exist_ok=True)
        sentinel = src_dir / "keep_me.txt"
        sentinel.write_text("readonly", encoding="utf-8")

        old_env = os.environ.get("ARCHIVE_V2_ROOT")
        os.environ["ARCHIVE_V2_ROOT"] = str(fake_v2)
        try:
            b1 = create_batch("测试批次:2026/01", str(src_dir), mode="bulk")
            assert b1["batch_id"] == "测试批次_2026_01", b1
            assert (fake_v2 / "workspaces" / b1["batch_id"] / "state.db").is_file()

            # 同名同源可命中复用
            hit = find_existing_batch("测试批次:2026/01", str(src_dir))
            assert hit is not None and hit["batch_id"] == b1["batch_id"], hit

            # 重名自动追加 _2
            b2 = create_batch("测试批次:2026/01", str(src_dir), mode="bulk")
            assert b2["batch_id"] == "测试批次_2026_01_2", b2

            # 安全防穿越校验
            try:
                delete_batch_workspace("../原始样本只读目录")
                raise AssertionError("应该拒绝路径穿越删除")
            except ValueError:
                pass

            # 删除工作区目录但绝不碰源目录
            assert delete_batch_workspace(b1["batch_id"]) is True
            assert not (fake_v2 / "workspaces" / b1["batch_id"]).exists()
            assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "readonly"
            assert delete_batch_workspace(b2["batch_id"]) is True
        finally:
            if old_env is None:
                os.environ.pop("ARCHIVE_V2_ROOT", None)
            else:
                os.environ["ARCHIVE_V2_ROOT"] = old_env
    print("  [PASS] create_batch 按批次名命名/重名 _2 + find_existing_batch + delete_batch_workspace 安全删除")


def test_paper_exporter_hierarchical_images() -> None:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        src_dir = base / "src"
        src_dir.mkdir()
        img1 = src_dir / "p1.png"
        img2 = src_dir / "p2.png"
        img3 = src_dir / "p3.png"
        Image.new("RGB", (200, 300), color=(250, 250, 250)).save(img1)
        Image.new("RGB", (200, 300), color=(240, 240, 245)).save(img2)
        Image.new("RGB", (200, 300), color=(235, 245, 240)).save(img3)

        out_root = base / "exp"
        with BatchStore("test_hier_exp", workspace_root=base / "ws") as st:
            st.create_or_update_batch(name="分层导出测试", input_root=str(src_dir), mode="bulk")
            pid = st.upsert_person("测试甲", "测试甲")
            pg1 = st.upsert_page(person_id=pid, rel_path="测试甲/p1.png", abs_path=str(img1), file_bytes=img1.stat().st_size)
            pg2 = st.upsert_page(person_id=pid, rel_path="测试甲/p2.png", abs_path=str(img2), file_bytes=img2.stat().st_size)
            pg3 = st.upsert_page(person_id=pid, rel_path="测试甲/p3.png", abs_path=str(img3), file_bytes=img3.stat().st_size)
            st.replace_person_materials(
                pid,
                [
                    {
                        "material_id": "m_edu",
                        "page_ids": [pg1],
                        "category_no": 4,
                        "sub_category": "4-1",
                        "archive_code": "4-1-1",
                        "standard_title": "毕业证书",
                        "sort_seq": 1,
                    },
                    {
                        "material_id": "m_eval",
                        "page_ids": [pg2],
                        "category_no": 3,
                        "sub_category": None,
                        "archive_code": "3-1",
                        "standard_title": "年度考核登记表（2020年度）",
                        "sort_seq": 2,
                    },
                    {
                        # 模拟历史脏批次遗留跨大类子目：第 6 类错挂 4-1，导出时必须平铺在 06_党团材料/ 下
                        "material_id": "m_dirty_cat6",
                        "page_ids": [pg3],
                        "category_no": 6,
                        "sub_category": "4-1",
                        "archive_code": "6-1",
                        "standard_title": "入党申请书",
                        "sort_seq": 3,
                    },
                ],
            )
            res = export_person_paper(st, pid, out_root, export_images=True)
            img_dir = Path(res["files"]["images_dir"])
            edu_files = list((img_dir / "04_学历学位职称培训材料" / "4-1_学历学位材料").glob("*.png"))
            eval_files = list((img_dir / "03_鉴定考核考察材料").glob("*.png"))
            cat6_flat = list((img_dir / "06_党团材料").glob("*.png"))
            cat6_dirty_sub = img_dir / "06_党团材料" / "4-1_学历学位材料"
            assert len(edu_files) == 1, list(img_dir.rglob("*"))
            assert len(eval_files) == 1, list(img_dir.rglob("*"))
            assert len(cat6_flat) == 1 and not cat6_dirty_sub.exists(), list(img_dir.rglob("*"))

            # 检查 页码对照表.csv 中的「排序后文件名」为相对路径
            map_csv = Path(res["files"]["map_csv"])
            with map_csv.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            hdr = rows[0]
            col_idx = hdr.index("排序后文件名")
            rel_paths = [r[col_idx] for r in rows[1:]]
            assert any(p.startswith("04_学历学位职称培训材料/4-1_学历学位材料/") for p in rel_paths), rel_paths
            assert any(p.startswith("03_鉴定考核考察材料/") for p in rel_paths), rel_paths
            assert any(p.startswith("06_党团材料/") and "4-1_" not in p for p in rel_paths), rel_paths
    print("  [PASS] paper_exporter 分层子目录图片导出（含历史脏跨类子目平铺兜底）与页码对照表相对路径")


def test_export_input_root_parent_collision_blocked() -> None:
    import asyncio
    from fastapi import HTTPException
    from app.api.routes_export import ExportReq, api_run_export

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        fake_v2 = base / "v2"
        src_parent = base / "档案"
        src_dir = src_parent / "同名批次"
        src_dir.mkdir(parents=True, exist_ok=True)
        old_env = os.environ.get("ARCHIVE_V2_ROOT")
        os.environ["ARCHIVE_V2_ROOT"] = str(fake_v2)
        try:
            b = create_batch("同名批次", str(src_dir), mode="bulk")
            req = ExportReq(paper=True, pdf=False, output_root=str(src_parent))
            try:
                asyncio.run(api_run_export(b["batch_id"], req))
                raise AssertionError("应该拦截 output_root=input_root.parent 且批次名与 input_root.name 同名的碰撞")
            except HTTPException as exc:
                assert exc.status_code == 400, (exc.status_code, exc.detail)
        finally:
            if old_env is None:
                os.environ.pop("ARCHIVE_V2_ROOT", None)
            else:
                os.environ["ARCHIVE_V2_ROOT"] = old_env
    print("  [PASS] routes_export 拦截批次名与 input_root 同名且导出选父目录的碰撞 (400)")


def main() -> None:
    print("=== V2.0 核心引擎纯 CPU 单元测试 ===")
    test_schema_v2()
    test_db_lifecycle_and_lock()
    test_l1_year_anchor_separates_cross_year_assessments()
    test_rules_and_prompt_and_vlm()
    test_title_paren_and_divider_pages()
    test_custom_cat3_subcategory()
    test_transfer_to_person_and_progress_events()
    test_upsert_page_blank_and_lock()
    test_layout_subtitle_merge_and_normalize_title()
    test_sanitize_sub_category_anti_cross_cat()
    test_batch_naming_and_safe_delete()
    test_paper_exporter_hierarchical_images()
    test_export_input_root_parent_collision_blocked()
    print("=== 全部通过 ===")


if __name__ == "__main__":
    main()
