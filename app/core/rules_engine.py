# -*- coding: utf-8 -*-
"""V2.0 可热更新规则引擎、历史备份回滚、多日期/编号重算与 LOO 原型直通层。"""

from __future__ import annotations

import copy
import re
import shutil
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

import numpy as np
import yaml  # type: ignore

from .layout import normalize_standard_title
from .paths import get_paths


def _date_sort_key(date_str: Optional[str]) -> tuple[int, int, int]:
    if not date_str:
        return (9999, 12, 31)
    m = re.match(r"^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?$", str(date_str).strip())
    if not m:
        return (9999, 12, 31)
    return (int(m.group(1)), int(m.group(2) or 12), int(m.group(3) or 31))


def _date_cmp_value(date_str: str) -> tuple[int, int, int]:
    m = re.match(r"^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?$", str(date_str).strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


class RulesEngineV2:
    """支持热加载、校验、历史快照与人工锁定保护的 V2.0 规则引擎。"""

    def __init__(self, rules_path: Optional[Path] = None) -> None:
        self.rules_path = Path(rules_path) if rules_path else get_paths()["rules_yaml"]
        self.config: dict[str, Any] = {}
        self.load_ms: float = 0.0
        self.reload()

    def reload(self, new_path: Optional[Path] = None) -> float:
        if new_path is not None:
            self.rules_path = Path(new_path)
        t0 = time.perf_counter()
        with self.rules_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict):
            raise ValueError(f"规则 YAML 根节点必须是 mapping: {self.rules_path}")
        self.config = data
        self.load_ms = (time.perf_counter() - t0) * 1000.0
        return self.load_ms

    @staticmethod
    def validate_config_dict(cfg: dict[str, Any]) -> tuple[bool, list[str]]:
        errs: list[str] = []
        if not isinstance(cfg, dict):
            return False, ["配置必须是对象"]
        for key in ("categories", "subcategories", "numbering", "date_policy", "exclude_rules"):
            if key not in cfg:
                errs.append(f"缺少必填顶层节: {key}")
        cats = cfg.get("categories") or []
        if not isinstance(cats, list) or len(cats) < 10:
            errs.append("categories 必须包含完整的 1–10 大类列表")
        subs = cfg.get("subcategories")
        if not isinstance(subs, dict):
            errs.append("subcategories 必须是对象")
        else:
            seen_codes: set[str] = set()
            for raw_cat_key, cat_subs in subs.items():
                try:
                    cno = int(str(raw_cat_key).strip())
                except (TypeError, ValueError):
                    errs.append(f"subcategories 大类键非法（须为 1–10）: {raw_cat_key}")
                    continue
                if cno < 1 or cno > 10:
                    errs.append(f"subcategories 大类键超出 1–10 范围: {raw_cat_key}")
                    continue
                if cat_subs is None or cat_subs == {}:
                    continue
                if not isinstance(cat_subs, dict):
                    errs.append(f"subcategories[{raw_cat_key}] 必须是对象")
                    continue
                for code, meta in cat_subs.items():
                    code_s = str(code).strip()
                    if not code_s or not re.match(r"^[0-9]+(-[0-9A-Za-z]+)+$", code_s):
                        errs.append(f"第 {cno} 类子目编码格式非法（推荐如 {cno}-1）: {code}")
                        continue
                    if code_s in seen_codes:
                        errs.append(f"存在重复的二级子目编码: {code_s}")
                    seen_codes.add(code_s)
                    if not isinstance(meta, dict) or not str(meta.get("name") or "").strip():
                        errs.append(f"子目 {code_s} 缺少有效名称 name")
        return len(errs) == 0, errs

    def save_with_backup(self, new_cfg: dict[str, Any], history_dir: Optional[Path] = None) -> Path:
        ok, errs = self.validate_config_dict(new_cfg)
        if not ok:
            raise ValueError("; ".join(errs))
        hdir = history_dir or get_paths()["rules_history"]
        hdir.mkdir(parents=True, exist_ok=True)
        if self.rules_path.is_file():
            ts = time.strftime("%Y%m%d_%H%M%S")
            shutil.copy2(self.rules_path, hdir / f"rules_{ts}.yaml")
        with self.rules_path.open("w", encoding="utf-8") as f:
            yaml.safe_dump(new_cfg, f, allow_unicode=True, sort_keys=False)
        self.config = copy.deepcopy(new_cfg)
        return self.rules_path

    def list_history(self, history_dir: Optional[Path] = None) -> list[dict[str, Any]]:
        hdir = history_dir or get_paths()["rules_history"]
        if not hdir.exists():
            return []
        files = sorted(hdir.glob("rules_*.yaml"), reverse=True)
        return [
            {"filename": f.name, "size_bytes": f.stat().st_size, "mtime": f.stat().st_mtime}
            for f in files[:30]
        ]

    @property
    def version(self) -> str:
        return str(self.config.get("version", "unknown"))

    @property
    def two_char_whitelist(self) -> set[str]:
        ov = self.config.get("priority_overrides", {}) or {}
        return {str(w).strip() for w in ov.get("two_char_whitelist", ["自传", "奖状"])}

    @property
    def repeatable_titles(self) -> list[str]:
        ov = self.config.get("priority_overrides", {}) or {}
        return [str(w).strip() for w in ov.get("repeatable_continuation_titles", []) if str(w).strip()]

    @property
    def review_thresholds(self) -> dict[str, float]:
        r = self.config.get("review", {}) or {}
        return {
            "min_confidence": float(r.get("min_confidence", 0.55)),
            "fastpath_rule_score_min": float(r.get("fastpath_rule_score_min", 16.0)),
            "fastpath_rule_margin_min": float(r.get("fastpath_rule_margin_min", 6.0)),
            "fastpath_embed_sim_min": float(r.get("fastpath_embed_sim_min", 0.55)),
            "fastpath_embed_margin_min": float(r.get("fastpath_embed_margin_min", 0.05)),
        }

    def select_primary_date(self, date_candidates: list[dict[str, Any]]) -> Optional[str]:
        """根据 date_policy.multi_date_priority 与页尾 rel_y 二次加权选择主落款日期。"""
        if not date_candidates:
            return None
        policy = self.config.get("date_policy", {}) or {}
        mode = str(policy.get("multi_date_priority", "final_approval_then_latest"))
        ignore_roles = set(policy.get("ignore_roles", ["birth"]))
        valid = [c for c in date_candidates if c.get("date") and str(c.get("role", "other")) not in ignore_roles]
        if not valid:
            return None
        if mode == "latest":
            valid.sort(key=lambda c: _date_cmp_value(str(c["date"])), reverse=True)
            return str(valid[0]["date"])
        if mode == "earliest":
            valid.sort(key=lambda c: _date_cmp_value(str(c["date"])))
            return str(valid[0]["date"])

        order_map = policy.get("role_priority_order", {}) or {}
        role_order: list[str] = order_map.get(
            mode, ["final_approval", "hr", "department", "meeting", "execution", "other"]
        )
        rank = {r: i for i, r in enumerate(role_order)}
        # 先按角色优先级升序；同角色优先靠页尾 (rel_y 大)，再按日期降序（最晚）
        valid.sort(
            key=lambda c: (
                rank.get(str(c.get("role", "other")), len(role_order)),
                -float(c.get("rel_y", 0.0) or 0.0),
                tuple(-x for x in _date_cmp_value(str(c["date"]))),
            )
        )
        return str(valid[0]["date"])

    def sanitize_sub_category(self, cat_no: Any, sub_category: Any) -> Optional[str]:
        """严格校验二级子目必须属于目标大类前缀且存在于当前规则配置，防止跨类串号。"""
        if cat_no is None or str(cat_no).strip().upper() == "EXCLUDE":
            return None
        try:
            cno = int(str(cat_no).strip())
        except (TypeError, ValueError):
            return None
        if sub_category is None:
            return None
        sub = str(sub_category).strip()
        if not sub or not sub.startswith(f"{cno}-"):
            return None
        subs = self.config.get("subcategories", {}) or {}
        cat_subs = subs.get(cno)
        if cat_subs is None:
            cat_subs = subs.get(str(cno))
        if not isinstance(cat_subs, dict) or sub not in cat_subs:
            return None
        return sub

    def _match_sub_category(self, cat_no: int, title: str, text_head: str) -> Optional[str]:
        subs = self.config.get("subcategories", {}) or {}
        cat_subs = subs.get(cat_no) or subs.get(str(cat_no))
        if not isinstance(cat_subs, dict):
            return None
        best_code: Optional[str] = None
        best_score = 0.0
        for code, meta in cat_subs.items():
            kws = meta.get("keywords", []) if isinstance(meta, dict) else []
            sc = 0.0
            for kw in kws:
                if not kw:
                    continue
                if kw in title:
                    sc += len(kw) * 2.0
                elif kw in text_head:
                    sc += len(kw) * 0.6
            if sc > best_score:
                best_score = sc
                best_code = str(code)
        return best_code

    def _check_exclude(
        self,
        *,
        is_blank: bool,
        title: str,
        corner_text: str,
        header_text: str,
        body_head: str,
        body_all: str = "",
    ) -> tuple[bool, Optional[str], bool]:
        if is_blank:
            return True, "纯白/空白废页，不归档", True
        excl = self.config.get("exclude_rules", {}) or {}
        unit_extra = (self.config.get("unit_custom", {}) or {}).get("extra_exclude_keywords", []) or []

        # 通用类目标题分隔页剔除（严格校验正文长度与无表单字段，防误杀带正文的「自传」等短标题）
        div_policy = excl.get("divider_page_policy", {}) or {}
        if div_policy.get("enabled", False):
            max_chars = int(div_policy.get("max_body_chars", 45))
            raw_zone = body_all or body_head or title
            stripped = re.sub(r"(第\s*\d+\s*页|共\s*\d+\s*页|\d+\s*/\s*\d+|示例文本.*)", "", raw_zone)
            effective_body = re.sub(r"[\s\u3000·•—–\-_=:：;；,.，。!！?？【】\[\]()（）《》\"'“”‘’]", "", stripped)
            body_has_form = bool(
                re.search(
                    r"(姓名|性别|出生|民族|籍贯|(?:19|20)\d{2}\s*年|审批表|登记表|申请书|志愿书|评审表|成绩单|证书|意见[:：]|单位[:：]|签名|签字|盖章|公章|填表|身份证|本人)",
                    stripped,
                )
            )
            if 0 < len(effective_body) <= max_chars and not body_has_form:
                title_norm = re.sub(r"[\s\u3000·•—–\-_=:：,.，。【】\[\]《》\"'“”‘’]", "", title or "")
                probe_candidates = [c for c in (effective_body, title_norm) if c]
                for pat in div_policy.get("patterns", []) or []:
                    if not pat:
                        continue
                    if any(re.match(pat, cand) for cand in probe_candidates):
                        return True, "类目标题分隔页，非归档正文", True

        talk_policy = excl.get("talk_record_policy", {}) or {}
        combined = f"{title}\n{corner_text}\n{header_text}\n{body_head[:260]}"
        for pat in talk_policy.get("exclude_patterns", []):
            if pat and re.search(pat, combined):
                return True, f"谈话记录区分规则：命中'{pat}'（同本人谈话不归档）", True

        title_corner = f"{title}\n{corner_text}"
        for item in excl.get("drop_by_title", []) or []:
            word = str(item.get("word", "")).strip() if isinstance(item, dict) else str(item).strip()
            reason = str(item.get("reason", f"命中标题剔除词: {word}")) if isinstance(item, dict) else f"命中剔除词: {word}"
            if word and word in title_corner:
                return True, reason, True

        sig_zone = f"{title}\n{corner_text}\n{header_text}"
        for item in list(excl.get("default_keywords", []) or []) + list(unit_extra):
            word = str(item.get("word", "")).strip() if isinstance(item, dict) else str(item).strip()
            reason = str(item.get("reason", f"命中剔除词: {word}")) if isinstance(item, dict) else f"命中剔除词: {word}"
            if word and word in sig_zone:
                return True, reason, True
        return False, None, False

    def score_material(
        self,
        *,
        is_blank: bool = False,
        merged_title: Optional[str] = None,
        corner_badges: Optional[list[str]] = None,
        header_text: str = "",
        footer_text: str = "",
        full_text: str = "",
        date_candidates: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        title_raw = re.sub(r"\s+", "", merged_title or "")
        aliases = (self.config.get("unit_custom", {}) or {}).get("extra_title_aliases", {}) or {}
        title = str(aliases.get(title_raw, title_raw))
        fallback_snips = [full_text[:250]] if full_text else []
        if full_text and len(full_text) > 250:
            fallback_snips.append(full_text[-250:])
        std_title = normalize_standard_title(title, fallback_texts=fallback_snips) if title else ""
        corner_text = " ".join(re.sub(r"\s+", "", b) for b in (corner_badges or []) if b)
        header_clean = re.sub(r"\s+", "", header_text or "")
        footer_clean = re.sub(r"\s+", "", footer_text or "")
        body_head = re.sub(r"\s+", "", full_text[:900] if full_text else "")
        body_all = re.sub(r"\s+", "", full_text or "")

        is_excl, excl_reason, strong_excl = self._check_exclude(
            is_blank=is_blank,
            title=title,
            corner_text=corner_text,
            header_text=header_clean,
            body_head=body_head,
            body_all=body_all,
        )
        if is_excl:
            return {
                "category_no": "EXCLUDE",
                "sub_category": None,
                "is_excluded": True,
                "exclude_reason": excl_reason,
                "standard_title": title or ("空白页" if is_blank else "剔除件"),
                "document_date": self.select_primary_date(date_candidates or []),
                "top_score": 100.0 if strong_excl else 20.0,
                "second_score": 0.0,
                "margin": 100.0 if strong_excl else 20.0,
                "matched_hits": [excl_reason],
                "rule_source": "exclude_rule",
                "rule_high_conf": bool(strong_excl),
            }

        ov = self.config.get("priority_overrides", {}) or {}
        badge_probe = f"{corner_text} {header_clean}"
        for rule in ov.get("corner_badge_rules", []) or []:
            if any(tok and tok in badge_probe for tok in (rule.get("match_any", []) or [])):
                return {
                    "category_no": int(rule["target_cat"]),
                    "sub_category": rule.get("target_sub"),
                    "is_excluded": False,
                    "exclude_reason": None,
                    "standard_title": std_title or "干部任免审批表（审查专用）",
                    "document_date": self.select_primary_date(date_candidates or []),
                    "top_score": 95.0,
                    "second_score": 0.0,
                    "margin": 95.0,
                    "matched_hits": [f"corner_badge:{rule.get('note', '')}"],
                    "rule_source": "corner_badge_override",
                    "rule_high_conf": True,
                }

        talk_policy = (self.config.get("exclude_rules", {}) or {}).get("talk_record_policy", {}) or {}
        talk_probe = f"{title}\n{header_clean}\n{body_head[:300]}"
        for pat in talk_policy.get("keep_as_cat6_patterns", []) or []:
            if pat and re.search(pat, talk_probe):
                return {
                    "category_no": 6,
                    "sub_category": None,
                    "is_excluded": False,
                    "exclude_reason": None,
                    "standard_title": std_title or "谈话记录",
                    "document_date": self.select_primary_date(date_candidates or []),
                    "top_score": 30.0,
                    "second_score": 0.0,
                    "margin": 30.0,
                    "matched_hits": [f"talk_keep_cat6:{pat}"],
                    "rule_source": "talk_record_policy",
                    "rule_high_conf": True,
                }

        two_char_wl = self.two_char_whitelist
        zw = self.config.get("zone_weights", {}) or {}
        w_corner = float(zw.get("corner_badge", 1.5))
        w_title = float(zw.get("title", 1.35))
        w_header = float(zw.get("header", 1.0))
        w_body = float(zw.get("body_head", 0.55))
        w_footer = float(zw.get("footer", 0.35))

        scores: dict[int, float] = {}
        hits: dict[int, list[str]] = defaultdict(list)

        for cat in self.config.get("categories", []) or []:
            raw_no = cat.get("no", cat.get(False))
            if raw_no is None:
                continue
            cat_no = int(raw_no)
            kws = cat.get("keywords", {}) or {}
            cat_excl = cat.get("exclude", []) or []
            if any(ew and (ew in title or ew in corner_text) for ew in cat_excl):
                scores[cat_no] = 0.0
                continue

            total_sc = 0.0
            matched_in_title = False
            for kw, base_w in sorted(kws.items(), key=lambda kv: (-len(kv[0]), -float(kv[1]))):
                kw_clean = re.sub(r"\s+", "", str(kw))
                if not kw_clean:
                    continue
                if len(kw_clean) == 2 and kw_clean in two_char_wl and title == kw_clean:
                    total_sc += float(base_w) * w_title * 1.15
                    hits[cat_no].append(f"whitelist:{kw_clean}")
                    matched_in_title = True
                    continue
                zone_sc = 0.0
                if kw_clean in corner_text:
                    zone_sc = max(zone_sc, float(base_w) * w_corner)
                    hits[cat_no].append(f"corner:{kw_clean}")
                if kw_clean in title:
                    mult = w_title if not matched_in_title or len(kw_clean) >= 4 else w_title * 0.25
                    zone_sc = max(zone_sc, float(base_w) * mult)
                    hits[cat_no].append(f"title:{kw_clean}")
                    matched_in_title = True
                if kw_clean in header_clean and kw_clean not in title:
                    zone_sc = max(zone_sc, float(base_w) * w_header * 0.7)
                    hits[cat_no].append(f"header:{kw_clean}")
                if zone_sc == 0.0 and kw_clean in body_head:
                    zone_sc = float(base_w) * w_body
                    hits[cat_no].append(f"body:{kw_clean}")
                if zone_sc == 0.0 and kw_clean in footer_clean:
                    zone_sc = float(base_w) * w_footer
                total_sc += zone_sc
            scores[cat_no] = round(total_sc, 3)

        unit_custom = self.config.get("unit_custom", {}) or {}
        aux_headers = [re.sub(r"\s+", "", h) for h in unit_custom.get("auxiliary_headers", []) or []]
        bonus_cfg = unit_custom.get("auxiliary_header_context_bonus", {}) or {}
        if aux_headers and bonus_cfg:
            probe_hdr = f"{header_clean} {title} {body_head[:200]}"
            if any(h and h in probe_hdr for h in aux_headers) and any(
                c and c in probe_hdr for c in (bonus_cfg.get("require_any_context", []) or [])
            ):
                tcat = int(bonus_cfg.get("target_cat", 3))
                scores[tcat] = round(scores.get(tcat, 0.0) + float(bonus_cfg.get("bonus", 3.0)), 3)

        # 标题或角标明确不含排除词时，正文若提及“投票/选举”不误杀；但出现“作废/同本人谈话/草稿”则禁止直通
        strong_risk_words = ("作废", "重份", "草稿", "同本人谈话", "本人谈话记录")
        has_conflict = any(w in body_all for w in strong_risk_words)

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        top_cat, top_score = ranked[0] if ranked else (10, 0.0)
        second_score = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = round(top_score - second_score, 3)
        sub_cat = self.sanitize_sub_category(top_cat, self._match_sub_category(top_cat, title, body_head))

        thr = self.review_thresholds
        rule_high_conf = (
            top_score >= thr["fastpath_rule_score_min"]
            and margin >= thr["fastpath_rule_margin_min"]
            and not has_conflict
        )
        return {
            "category_no": top_cat if top_score > 0 else None,
            "sub_category": sub_cat,
            "is_excluded": False,
            "exclude_reason": None,
            "standard_title": std_title or (body_head[:20] if body_head else "未命名材料"),
            "document_date": self.select_primary_date(date_candidates or []),
            "top_score": round(top_score, 3),
            "second_score": round(second_score, 3),
            "margin": margin,
            "has_exclude_conflict": has_conflict,
            "matched_hits": hits.get(top_cat, [])[:8],
            "rule_source": "multi_zone_rules",
            "rule_high_conf": rule_high_conf,
        }

    def sort_and_assign_codes(self, materials: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """执行类内逻辑/锚点/日期排序与两级/三级编号（严格避开 manual_lock 编号防撞号）。"""
        policy = self.config.get("date_policy", {}) or {}
        missing_pos = str(policy.get("missing_date_position", "end_and_flag"))
        anchors = policy.get("category_10_anchors", {}) or {}
        pin_first = list(anchors.get("pin_first", []))
        pin_last = list(anchors.get("pin_last", []))

        numbering = self.config.get("numbering", {}) or {}
        default_fmt = str(numbering.get("default_format", "{cat}-{seq}"))
        sub_fmt = str(numbering.get("sub_category_format", "{cat}-{sub_idx}-{seq}"))
        three_cats = {int(c) for c in numbering.get("three_level_categories", []) or []}
        three_fmt = str(numbering.get("three_level_format", "{cat}-{seq}-{page_seq}"))
        respect_lock = bool(numbering.get("respect_manual_lock", True))

        by_cat: dict[int, list[dict[str, Any]]] = defaultdict(list)
        excluded: list[dict[str, Any]] = []
        for mat in materials:
            out = dict(mat)
            if out.get("is_excluded") or str(out.get("category_no")) == "EXCLUDE":
                out["archive_code"] = None
                excluded.append(out)
                continue
            try:
                cno = int(out.get("category_no", 10))
            except (TypeError, ValueError):
                cno = 10
            if out.get("date_candidates") and not (respect_lock and out.get("manual_lock")):
                out["document_date"] = self.select_primary_date(out["date_candidates"])
            by_cat[cno].append(out)

        result: list[dict[str, Any]] = []
        sort_seq_global = 0
        for cat_no in sorted(by_cat.keys()):
            items = by_cat[cat_no]

            def skey(d: dict[str, Any]) -> tuple[Any, ...]:
                t = str(d.get("standard_title") or "")
                ar = 1
                if cat_no == 10:
                    if any(k in t for k in pin_first):
                        ar = 0
                    elif any(k in t for k in pin_last):
                        ar = 2
                dv = d.get("document_date")
                mr = 0 if dv else (-1 if missing_pos == "start" else 1)
                return (str(d.get("sub_category") or ""), ar, mr, _date_sort_key(dv), t)

            items.sort(key=skey)
            locked_codes: set[str] = set()
            if respect_lock:
                for d in items:
                    if d.get("manual_lock") and d.get("archive_code"):
                        locked_codes.add(str(d["archive_code"]))
            used_codes: set[str] = set(locked_codes)
            sub_counters: dict[str, int] = defaultdict(int)
            cat_seq = 0

            for d in items:
                sort_seq_global += 1
                d["sort_seq"] = sort_seq_global
                if not d.get("document_date") and missing_pos == "end_and_flag":
                    d["needs_review"] = True
                if respect_lock and d.get("manual_lock"):
                    result.append(d)
                    continue

                sub_code = self.sanitize_sub_category(cat_no, d.get("sub_category"))
                d["sub_category"] = sub_code
                if sub_code and "-" in str(sub_code):
                    sub_idx = str(sub_code).split("-", 1)[1]
                    while True:
                        sub_counters[sub_idx] += 1
                        cand = sub_fmt.format(cat=cat_no, sub_idx=sub_idx, seq=sub_counters[sub_idx])
                        if cand not in used_codes:
                            d["archive_code"] = cand
                            used_codes.add(cand)
                            break
                elif cat_no in three_cats:
                    while True:
                        cat_seq += 1
                        cand = three_fmt.format(cat=cat_no, seq=cat_seq, page_seq=1)
                        if cand not in used_codes:
                            d["archive_code"] = cand
                            used_codes.add(cand)
                            break
                else:
                    while True:
                        cat_seq += 1
                        cand = default_fmt.format(cat=cat_no, seq=cat_seq)
                        if cand not in used_codes:
                            d["archive_code"] = cand
                            used_codes.add(cand)
                            break
                result.append(d)

        for idx, d in enumerate(excluded):
            d["sort_seq"] = sort_seq_global + idx + 1
            result.append(d)
        return result


def build_similar_review_clusters(
    pending_materials: list[dict[str, Any]],
    embeddings_by_page_id: dict[int, np.ndarray],
    *,
    similarity_threshold: float = 0.78,
) -> list[dict[str, Any]]:
    """按向量余弦相似度聚合待复核材料簇，支撑 Web 复核台一键批量确认/改类。"""
    items_with_vec: list[tuple[dict[str, Any], int, np.ndarray]] = []
    for m in pending_materials:
        pids = m.get("page_ids") or []
        if not pids:
            continue
        pid0 = int(pids[0])
        vec = embeddings_by_page_id.get(pid0)
        if vec is None:
            continue
        n = float(np.linalg.norm(vec))
        if n > 0:
            items_with_vec.append((m, pid0, vec / n))

    clusters: list[dict[str, Any]] = []
    assigned: set[str] = set()
    for i, (mi, pidi, vi) in enumerate(items_with_vec):
        mid_i = str(mi["material_id"])
        if mid_i in assigned:
            continue
        members = [mid_i]
        sims: list[float] = [1.0]
        assigned.add(mid_i)
        for j in range(i + 1, len(items_with_vec)):
            mj, _, vj = items_with_vec[j]
            mid_j = str(mj["material_id"])
            if mid_j in assigned:
                continue
            sim = float(np.dot(vi, vj))
            if sim >= similarity_threshold:
                members.append(mid_j)
                sims.append(sim)
                assigned.add(mid_j)
        clusters.append(
            {
                "cluster_id": f"sim_{len(clusters):03d}",
                "label_hint": mi.get("standard_title") or "未命名簇",
                "rep_material_id": mid_i,
                "rep_page_id": pidi,
                "member_ids": members,
                "avg_similarity": round(sum(sims) / len(sims), 4),
            }
        )
    clusters.sort(key=lambda c: len(c["member_ids"]), reverse=True)
    return clusters
