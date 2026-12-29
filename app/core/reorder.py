# -*- coding: utf-8 -*-
"""V2.0 生产级四层漏斗聚份与页序重排引擎（全面攻克 P0 Gate 4 实测短板）。

核心升级点：
1. L1 新增年份锚点拆分：标题归一化键保留并提取 (20XX年度)，彻底解决同一人员多份跨年《年度考核登记表》混簇！
   且续页（如 '主管领导评语 ... 2021年1月'）自动反推所属考核年度 '2020年度'！
2. L2 增强从属副标题与表格指纹：覆盖 '入党志愿'/'支部大会决议' 等常见从属页，识别跨页断句正文首行。
3. L3 bge-reranker-v2-m3 FP16 ONNX（动态 padding + 硬断言 CUDAExecutionProvider）。
4. L4 真正接通 Qwen3-4B-Instruct-2507：对低 margin 续页归属与低置信页序执行匿名语义精判！
5. 严格遵守匿名防作弊契约（assert_no_leakage）与 100% 异人冲突预警防线！
"""

from __future__ import annotations

import copy
import gc
import itertools
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from .ocr import preload_cuda_and_verify
from .paths import resolve_model_path


FORBIDDEN_LEAK_KEYS = {
    "filename", "orig_filename", "rel_path", "abs_path", "full_path", "path",
    "mtime", "ctime", "timestamp", "orig_index", "source_index", "doc_id",
    "page_in_doc", "category_no", "sub_category", "is_excluded", "document_date", "ground_truth",
}


@dataclass(frozen=True)
class AnonPageInput:
    anon_id: str
    person_folder_label: str
    width: int
    height: int
    is_blank: bool
    merged_title: Optional[str]
    corner_badges: tuple[str, ...]
    header_text: str
    footer_text: str
    explicit_page_no: Optional[int]
    explicit_page_total: Optional[int]
    detected_names: tuple[str, ...]
    table_cols: tuple[float, ...]
    full_text: str
    head_text: str
    tail_text: str
    line_count: int
    char_count: int

    def to_safe_dict(self) -> dict[str, Any]:
        return asdict(self)


def assert_no_leakage(items: list[AnonPageInput | dict[str, Any]]) -> None:
    for it in items:
        d = it.to_safe_dict() if isinstance(it, AnonPageInput) else dict(it)
        leaked = FORBIDDEN_LEAK_KEYS.intersection(d.keys())
        if leaked:
            raise AssertionError(f"防作弊告警：匿名输入含泄漏字段 {sorted(leaked)}")
        aid = str(d.get("anon_id", ""))
        if not aid.startswith("shuf_"):
            raise AssertionError(f"防作弊告警：anon_id '{aid}' 非匿名格式 shuf_XXX")


# ==============================================================================
# 纯 ONNX Runtime GPU Embedding / Reranker（动态 padding + 硬断言 GPU）
# ==============================================================================

def _resolve_pad(tok: Any, cands: tuple[str, ...], default_id: int) -> tuple[str, int]:
    for c in cands:
        tid = tok.token_to_id(c)
        if tid is not None:
            return c, int(tid)
    return cands[0], default_id


def _discover_tok_dir(model_path: Path) -> Path:
    for d in (model_path.parent, model_path.parent.parent):
        if (d / "tokenizer.json").is_file():
            return d
    raise FileNotFoundError(f"未找到 tokenizer.json (model={model_path})")


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -30.0, 30.0)))


def _softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    e = np.exp(x - np.max(x, axis=axis, keepdims=True))
    return e / np.sum(e, axis=axis, keepdims=True)


class OnnxEmbeddingEncoderV2:
    def __init__(self, model_path: Optional[Path] = None, *, max_length: int = 512, require_gpu: bool = True) -> None:
        self.model_path = model_path or resolve_model_path("embedding")
        if not self.model_path or not self.model_path.is_file():
            raise FileNotFoundError(f"未找到 Embedding ONNX 模型: {self.model_path}")
        info = preload_cuda_and_verify()
        if require_gpu and not info["has_cuda"]:
            raise RuntimeError(f"CUDAExecutionProvider 不可用: {info['available_providers']}")

        import onnxruntime as ort  # type: ignore
        from tokenizers import Tokenizer  # type: ignore

        self.tokenizer = Tokenizer.from_file(str(_discover_tok_dir(self.model_path) / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_length)
        ptok, pid = _resolve_pad(self.tokenizer, ("[PAD]", "<pad>"), 0)
        self.tokenizer.enable_padding(pad_id=pid, pad_token=ptok)
        self.session = ort.InferenceSession(
            str(self.model_path),
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"] if info["has_cuda"] else ["CPUExecutionProvider"],
        )
        self.input_names = {i.name for i in self.session.get_inputs()}
        self.provider = self.session.get_providers()[0]
        if require_gpu and self.provider != "CUDAExecutionProvider":
            raise RuntimeError(f"Embedding 静默回退 CPU: {self.session.get_providers()}")

    def encode(self, texts: list[str], batch_size: int = 16) -> np.ndarray:
        if not texts:
            return np.zeros((0, 512), dtype=np.float32)
        out_vecs: list[np.ndarray] = []
        for i in range(0, len(texts), batch_size):
            batch = [t if t.strip() else "空白" for t in texts[i : i + batch_size]]
            encs = self.tokenizer.encode_batch(batch)
            feed: dict[str, np.ndarray] = {
                "input_ids": np.array([e.ids for e in encs], dtype=np.int64),
                "attention_mask": np.array([e.attention_mask for e in encs], dtype=np.int64),
            }
            if "token_type_ids" in self.input_names:
                feed["token_type_ids"] = np.array([e.type_ids for e in encs], dtype=np.int64)
            hid = self.session.run(None, feed)[0]
            vecs = (hid[:, 0, :] if hid.ndim == 3 else hid).astype(np.float32)
            norms = np.linalg.norm(vecs, axis=1, keepdims=True)
            out_vecs.append(vecs / np.where(norms == 0.0, 1.0, norms))
        return np.vstack(out_vecs)

    def close(self) -> None:
        self.session = None
        self.tokenizer = None
        gc.collect()

    def __enter__(self) -> "OnnxEmbeddingEncoderV2":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


class OnnxRerankerV2:
    def __init__(self, model_path: Optional[Path] = None, *, max_length: int = 384, require_gpu: bool = True) -> None:
        self.model_path = model_path or resolve_model_path("reranker")
        if not self.model_path or not self.model_path.is_file():
            raise FileNotFoundError(f"未找到 Reranker ONNX 模型: {self.model_path}")
        info = preload_cuda_and_verify()
        if require_gpu and not info["has_cuda"]:
            raise RuntimeError(f"CUDAExecutionProvider 不可用: {info['available_providers']}")

        import onnxruntime as ort  # type: ignore
        from tokenizers import Tokenizer  # type: ignore

        self.tokenizer = Tokenizer.from_file(str(_discover_tok_dir(self.model_path) / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_length)
        ptok, pid = _resolve_pad(self.tokenizer, ("<pad>", "[PAD]"), 1)
        self.tokenizer.enable_padding(pad_id=pid, pad_token=ptok)
        self.session = ort.InferenceSession(
            str(self.model_path),
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"] if info["has_cuda"] else ["CPUExecutionProvider"],
        )
        self.input_names = {i.name for i in self.session.get_inputs()}
        self.provider = self.session.get_providers()[0]
        if require_gpu and self.provider != "CUDAExecutionProvider":
            raise RuntimeError(f"Reranker 静默回退 CPU: {self.session.get_providers()}")

    def score_pairs(self, pairs: list[tuple[str, str]], batch_size: int = 8) -> list[float]:
        if not pairs:
            return []
        out: list[float] = []
        for i in range(0, len(pairs), batch_size):
            encs = self.tokenizer.encode_batch(pairs[i : i + batch_size])
            feed: dict[str, np.ndarray] = {
                "input_ids": np.array([e.ids for e in encs], dtype=np.int64),
                "attention_mask": np.array([e.attention_mask for e in encs], dtype=np.int64),
            }
            if "token_type_ids" in self.input_names:
                feed["token_type_ids"] = np.array([e.type_ids for e in encs], dtype=np.int64)
            logits = np.asarray(self.session.run(None, feed)[0], dtype=np.float32)
            if logits.ndim == 2 and logits.shape[1] == 2:
                probs = _softmax(logits, axis=1)[:, 1]
            else:
                probs = _sigmoid(logits.reshape(-1))
            out.extend(float(p) for p in probs)
        return out

    def close(self) -> None:
        self.session = None
        self.tokenizer = None
        gc.collect()

    def __enter__(self) -> "OnnxRerankerV2":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


# ==============================================================================
# 异人冲突预警（单页夹串 + 整卷错名 100% 检出）
# ==============================================================================

def detect_foreign_pages(anon_items: list[AnonPageInput], expected_folder_person: str) -> dict[str, Any]:
    flagged: set[str] = set()
    reasons: dict[str, str] = {}
    name_counts: Counter[str] = Counter()
    for it in anon_items:
        if it.is_blank:
            continue
        for nm in it.detected_names:
            name_counts[nm] += 1
        if it.detected_names and expected_folder_person and expected_folder_person not in it.detected_names:
            flagged.add(it.anon_id)
            reasons[it.anon_id] = f"文件夹预期'{expected_folder_person}'，主体栏检出 {list(it.detected_names)}"

    dominant_name, dominant_cnt = (name_counts.most_common(1)[0] if name_counts else (None, 0))
    whole_mismatch = bool(
        dominant_name
        and expected_folder_person
        and dominant_name != expected_folder_person
        and dominant_cnt >= 2
        and name_counts.get(expected_folder_person, 0) == 0
    )
    if whole_mismatch:
        for it in anon_items:
            if not it.is_blank and it.anon_id not in flagged:
                flagged.add(it.anon_id)
                reasons[it.anon_id] = f"整卷错名预警：预期'{expected_folder_person}'，主导人名实为'{dominant_name}'({dominant_cnt}次)"
    return {
        "expected_person": expected_folder_person,
        "dominant_detected_name": dominant_name,
        "whole_folder_mismatch": whole_mismatch,
        "flagged_anon_ids": sorted(flagged),
        "reasons": reasons,
    }


# ==============================================================================
# L1（年份锚点防跨年混簇 + 同名大标题续页合并）
# ==============================================================================

_DEFAULT_REPEATABLE = (
    "自传", "思想汇报", "对照检查材料", "党性分析材料", "入党志愿书", "政治审查材料",
    "个人总结", "工作总结", "干部履历表", "年度考核登记表", "高等学校毕业生登记表",
    "专业技术职务任职资格认定表", "入党积极分子培养教育考察登记表", "公务员录用审批表",
    "公务员录用考察材料", "公务员登记表", "劳动合同书", "新录用公务员试用期满考核表",
    "干部人事档案目录", "干部任免审批表",
)
_CLOSING_RE = re.compile(r"(签名|签字|盖章|公章|此致|敬礼|申请人|填表人|经办人)")
_SECTION_PRIORS = [
    (re.compile(r"(基本情况|姓名|性别|出生年月|民族|籍贯)"), 1),
    (re.compile(r"(个人简历|工作简历|学习经历|主要经历|起止时间)"), 2),
    (re.compile(r"(家庭成员|主要社会关系|称谓|父母|配偶|子女)"), 3),
    (re.compile(r"(自述|本人情况|政治表现|工作业绩|现实表现|成绩|课程|入党志愿)"), 4),
    (re.compile(r"(主管领导评语|单位推荐意见|招录机关意见|所在部门意见|支部大会决议|审查意见|审核意见|审批意见|领导意见)"), 5),
]
# 已知从属子页标题 -> 归属主文档关键词提示（仅作为候选软加分，仍受姓名/页数/L4 校验）
_SUB_TITLE_TO_PARENT_HINTS: dict[str, tuple[str, ...]] = {
    "入党志愿": ("中国共产党入党志愿书", "入党志愿书"),
    "支部大会决议": ("中国共产党入党志愿书", "入党志愿书"),
    "自我鉴定": ("高等学校毕业生登记表", "毕业生登记表"),
    "主管领导评语": ("年度考核登记表",),
    "单位推荐意见": ("专业技术职务任职资格认定表", "任职资格"),
    "招录机关意见": ("公务员录用审批表",),
    "所在部门意见": ("新录用公务员试用期满考核表", "试用期满考核表"),
    "任免理由": ("干部任免审批表",),
    "民主测评情况": ("入党积极分子培养教育考察登记表",),
}
# 需要按年度/周期严格隔离防止跨年混簇的标题词
_YEAR_SENSITIVE_TITLES = ("年度考核登记表", "年度考核表", "平时考核", "专项考核", "思想汇报", "党性分析材料", "对照检查材料", "自传")


def _extract_year_anchor(it: AnonPageInput) -> Optional[str]:
    """提取材料所属年度锚点（解决 7 份不同年份《年度考核登记表》及多次《思想汇报》混簇！）。"""
    title = str(it.merged_title or "")
    head = str(it.head_text or "")
    # 1. 优先标题/首部显式 “20XX年度”
    for probe in (title, head[:180]):
        m = re.search(r"(19\d{2}|20\d{2})\s*年度", probe)
        if m:
            return f"{m.group(1)}年度"
    # 2. 考核表首页 “2020年1月1日” — “2020年12月31日”
    if "考核" in title:
        m_range = re.search(r"(19\d{2}|20\d{2})\s*年\s*1\s*月", head[:260])
        if m_range:
            return f"{m_range.group(1)}年度"
        # 续页 “主管领导评语 ... 2021年1月” 往往对应上一年考核年度
        m_eval = re.search(r"(19\d{2}|20\d{2})\s*年\s*0?1\s*月", it.tail_text[-140:] + " " + head[:140])
        if m_eval:
            return f"{int(m_eval.group(1)) - 1}年度"
    # 3. 思想汇报 / 党性分析 / 对照检查 / 自传 用落款年份-月份区分多次独立文档
    if any(k in title for k in ("思想汇报", "党性分析", "对照检查", "自传")):
        tail = re.sub(r"示例文本.*", "", it.tail_text)
        m_d = re.search(r"(19\d{2}|20\d{2})\s*年\s*(1[0-2]|0?[1-9])\s*月", tail[-100:])
        if m_d:
            return f"{int(m_d.group(1)):04d}-{int(m_d.group(2)):02d}"
    return None


def _normalize_title_base(title: Optional[str]) -> str:
    if not title:
        return ""
    s = str(title).strip()
    s = re.sub(r"[（(][^）)]{2,}[）)]\s*$", "", s)
    s = re.sub(r"[\s\u3000（）()【】\[\]—–\-_·:：]", "", s)
    s = re.sub(r"(续页|续|第[一二三四五六七八九十\d]+页)$", "", s)
    return s


def _looks_like_continuation_or_body(title: Optional[str]) -> bool:
    if not title:
        return True
    t = str(title).strip()
    if len(t) <= 1:
        return True
    if t in _SUB_TITLE_TO_PARENT_HINTS:
        return True
    # 先剥离尾部全/半角括注（兼容 OCR 偶发混用括号），防正规大标题带填写说明/年度括注被误踢为正文
    core = re.sub(r"[（(][^）)]{1,60}[）)]\s*$", "", t).strip() or t
    if len(core) <= 1:
        return True
    if core in _SUB_TITLE_TO_PARENT_HINTS:
        return True
    if any(p in core for p in ("，", "。", "；", "、", "：", ":")):
        if not (len(core) <= 18 and core.endswith(("表", "书", "单", "证", "报告", "材料", "决定", "通知", "鉴定"))):
            return True
    if len(core) >= 26 and not any(core.endswith(e) for e in ("表", "书", "单", "证", "报告", "材料", "决定", "通知", "鉴定", "说明", "目录")):
        return True
    return False


def _names_compatible(a: AnonPageInput, b: AnonPageInput) -> bool:
    if a.detected_names and b.detected_names:
        return bool(set(a.detected_names).intersection(b.detected_names))
    return True


def _cosine_tuple(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    na, nb = float(np.linalg.norm(va)), float(np.linalg.norm(vb))
    return float(np.dot(va, vb) / (na * nb)) if (na > 0 and nb > 0) else 0.0


def _lex_overlap(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    sa = {a[i : i + 2] for i in range(max(0, len(a) - 1))}
    sb = {b[i : i + 2] for i in range(max(0, len(b) - 1))}
    return len(sa & sb) / max(1, min(len(sa), len(sb))) if (sa and sb) else 0.0


def _ends_abruptly(it: AnonPageInput) -> bool:
    tail = re.sub(r"(示例文本.*|共\s*\d+\s*页.*|第\s*\d+\s*页.*|\d+\s+共\s*\d+\s*页.*)", "", it.tail_text or "").strip()
    if not tail or _CLOSING_RE.search(tail[-50:]):
        return False
    return not tail.endswith(("。", "！", "!", "；", "：", "）", ")", "”", '"'))


def _section_rank(it: AnonPageInput) -> float:
    txt = f"{it.merged_title or ''}\n{it.head_text}"
    rs = [r for pat, r in _SECTION_PRIORS if pat.search(txt)]
    return sum(rs) / len(rs) if rs else 3.0


def run_l1_grouping(anon_items: list[AnonPageInput], *, repeatable_titles: Optional[list[str]] = None) -> list[dict[str, Any]]:
    assert_no_leakage(anon_items)
    rep_set = {_normalize_title_base(t) for t in (repeatable_titles or _DEFAULT_REPEATABLE)}
    non_blank = [it for it in anon_items if not it.is_blank]

    parent = {it.anon_id: it.anon_id for it in non_blank}
    year_by_id = {it.anon_id: _extract_year_anchor(it) for it in non_blank}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def _years_compatible(a: AnonPageInput, b: AnonPageInput, is_year_sensitive: bool) -> bool:
        ya, yb = year_by_id[a.anon_id], year_by_id[b.anon_id]
        if ya and yb:
            return ya == yb
        # 对年度考核/思想汇报等敏感标题，若两者均无年度特征且都有相同显式 total 则放行，否则慎重
        if is_year_sensitive and (ya is None) != (yb is None):
            # 允许缺年度的续页（如“主管领导评语”无日期）先不强制阻断，仅靠显式页码判断
            return True
        return True

    by_title: dict[str, list[AnonPageInput]] = defaultdict(list)
    for it in non_blank:
        tk = _normalize_title_base(it.merged_title)
        if len(tk) >= 2 and not _looks_like_continuation_or_body(it.merged_title):
            by_title[tk].append(it)

    for tk, group in by_title.items():
        if len(group) < 2:
            continue
        is_ys = any(k in tk for k in _YEAR_SENSITIVE_TITLES)
        has_pno = any(it.explicit_page_no is not None or it.explicit_page_total is not None for it in group)
        is_rep = any(r and (r in tk or tk in r) for r in rep_set)

        if is_ys:
            # 严格按年度分桶（避免 2018~2024 7 份年度考核表或两份思想汇报混簇！）
            by_year: dict[str, list[AnonPageInput]] = defaultdict(list)
            no_year: list[AnonPageInput] = []
            for it in group:
                yr = year_by_id[it.anon_id]
                if yr:
                    by_year[yr].append(it)
                else:
                    no_year.append(it)
            # 对无显式年度但含页码的页，先按 (total, explicit_page_no) 与唯一同年份缺失该页码的桶配对（不强行跨年合并！）
            year_buckets: list[list[AnonPageInput]] = []
            for yr, items_y in by_year.items():
                # 同年度内再按页码不重复拆簇
                lcs: list[list[AnonPageInput]] = []
                for it in sorted(items_y, key=lambda x: (x.explicit_page_no or 999, x.anon_id)):
                    placed = False
                    for lc in lcs:
                        used_p = {x.explicit_page_no for x in lc if x.explicit_page_no is not None}
                        if (it.explicit_page_no is None or it.explicit_page_no not in used_p) and all(_names_compatible(it, x) for x in lc):
                            tot = next((x.explicit_page_total for x in lc if x.explicit_page_total is not None), it.explicit_page_total)
                            if tot is None or len(lc) < int(tot):
                                lc.append(it)
                                placed = True
                                break
                    if not placed:
                        lcs.append([it])
                year_buckets.extend(lcs)

            # 对无年度页（如思想汇报第 1 页无日期），只有当候选缺第 1 页的同标题桶 **唯一** 时才在 L1 锁定，否则交 L2/L4！
            for it in no_year:
                cands = []
                for lc in year_buckets:
                    used_p = {x.explicit_page_no for x in lc if x.explicit_page_no is not None}
                    tot = next((x.explicit_page_total for x in lc if x.explicit_page_total is not None), it.explicit_page_total)
                    if (
                        (it.explicit_page_no is None or it.explicit_page_no not in used_p)
                        and (tot is None or len(lc) < int(tot))
                        and all(_names_compatible(it, x) for x in lc)
                    ):
                        cands.append(lc)
                if len(cands) == 1:
                    cands[0].append(it)
                else:
                    year_buckets.append([it])

            for lc in year_buckets:
                if len(lc) >= 2:
                    for i in range(1, len(lc)):
                        union(lc[0].anon_id, lc[i].anon_id)
            continue

        if has_pno:
            buckets: list[list[AnonPageInput]] = []
            by_tot: dict[int, list[AnonPageInput]] = defaultdict(list)
            no_tot: list[AnonPageInput] = []
            for it in group:
                if it.explicit_page_total is not None:
                    by_tot[int(it.explicit_page_total)].append(it)
                else:
                    no_tot.append(it)
            for tot, items_t in by_tot.items():
                lcs = []
                for it in sorted(items_t, key=lambda x: (x.explicit_page_no or 999, x.anon_id)):
                    placed = False
                    for lc in lcs:
                        used_p = {x.explicit_page_no for x in lc if x.explicit_page_no is not None}
                        if (
                            (it.explicit_page_no is None or it.explicit_page_no not in used_p)
                            and len(lc) < tot
                            and all(_names_compatible(it, x) for x in lc)
                        ):
                            lc.append(it)
                            placed = True
                            break
                    if not placed:
                        lcs.append([it])
                buckets.extend(lcs)
            for it in no_tot:
                placed = False
                for lc in buckets:
                    tot = next((x.explicit_page_total for x in lc if x.explicit_page_total is not None), None)
                    used_p = {x.explicit_page_no for x in lc if x.explicit_page_no is not None}
                    if tot is not None and 1 not in used_p and len(lc) < int(tot) and all(_names_compatible(it, x) for x in lc):
                        lc.append(it)
                        placed = True
                        break
                if not placed:
                    buckets.append([it])
            for lc in buckets:
                for i in range(1, len(lc)):
                    union(lc[0].anon_id, lc[i].anon_id)
        elif is_rep and len(group) <= 6:
            lc = []
            for it in group:
                if not lc or all(_names_compatible(it, x) and _years_compatible(it, x, False) for x in lc):
                    lc.append(it)
            if len(lc) >= 2 and sum(1 for s in lc if _CLOSING_RE.search(s.tail_text[-60:])) <= 1:
                for i in range(1, len(lc)):
                    union(lc[0].anon_id, lc[i].anon_id)

    cmap: dict[str, list[AnonPageInput]] = defaultdict(list)
    for it in non_blank:
        cmap[find(it.anon_id)].append(it)

    clusters: list[dict[str, Any]] = []
    for idx, members in enumerate(cmap.values()):
        ms = sorted(members, key=lambda x: (0 if x.explicit_page_no is not None else 1, x.explicit_page_no or 999, x.anon_id))
        yr = next((year_by_id[m.anon_id] for m in ms if year_by_id[m.anon_id]), None)
        clusters.append(
            {
                "cluster_id": f"l1_{idx:03d}",
                "anchor_title": ms[0].merged_title,
                "anchor_title_key": _normalize_title_base(ms[0].merged_title),
                "year_tag": yr,
                "explicit_page_total": next((m.explicit_page_total for m in ms if m.explicit_page_total is not None), None),
                "members": [m.anon_id for m in ms],
                "ordered_anon_ids": [m.anon_id for m in ms],
                "needs_review": False,
                "ambiguous_attach": False,
                "l1_locked": all(m.explicit_page_no is not None for m in ms) and len(ms) > 1,
            }
        )
    return clusters


# ==============================================================================
# L2（从属副标题 + 列线指纹 + Embedding + 记录歧义待 L4 裁决）
# ==============================================================================

def run_l2_attach_untitled(
    anon_items: list[AnonPageInput],
    l1_clusters: list[dict[str, Any]],
    embeddings: Optional[np.ndarray],
    *,
    attach_threshold: float = 0.48,
    ambiguous_margin: float = 0.08,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (更新后的 clusters, 待 L4 裁决的歧义 orphan 列表)。"""
    assert_no_leakage(anon_items)
    item_by_id = {it.anon_id: it for it in anon_items}
    idx_by_id = {it.anon_id: i for i, it in enumerate(anon_items)}

    def is_orphan(c: dict[str, Any]) -> bool:
        if len(c["members"]) != 1:
            return False
        it = item_by_id[c["members"][0]]
        if it.explicit_page_no is not None and it.explicit_page_no >= 2:
            return True
        if _looks_like_continuation_or_body(it.merged_title):
            return True
        return False

    anchors = [copy.deepcopy(c) for c in l1_clusters if not is_orphan(c)]
    orphans = [copy.deepcopy(c) for c in l1_clusters if is_orphan(c)]
    if not anchors:
        return [copy.deepcopy(c) for c in l1_clusters], []

    l4_tasks: list[dict[str, Any]] = []
    for orph in orphans:
        o_item = item_by_id[orph["members"][0]]
        o_idx = idx_by_id[o_item.anon_id]
        o_year = _extract_year_anchor(o_item)
        parent_hints = _SUB_TITLE_TO_PARENT_HINTS.get(str(o_item.merged_title or "").strip(), ())

        scored: list[tuple[float, dict[str, Any]]] = []
        for anc in anchors:
            a_items = [item_by_id[aid] for aid in anc["members"]]
            a_head = a_items[0]
            if o_item.detected_names and a_head.detected_names and not set(o_item.detected_names).intersection(a_head.detected_names):
                continue
            tot = anc.get("explicit_page_total")
            if tot is not None and len(anc["members"]) >= int(tot):
                continue
            a_year = anc.get("year_tag")
            if o_year and a_year and o_year != a_year:
                continue

            emb_sim = 0.0
            if embeddings is not None:
                a_mean = np.mean(np.stack([embeddings[idx_by_id[aid]] for aid in anc["members"]], axis=0), axis=0)
                n = float(np.linalg.norm(a_mean))
                if n > 0:
                    a_mean /= n
                emb_sim = float(np.dot(embeddings[o_idx], a_mean))

            col_sim = max(_cosine_tuple(o_item.table_cols, ai.table_cols) for ai in a_items)
            ar_sim = max(0.0, 1.0 - abs((o_item.width / max(o_item.height, 1)) - (a_head.width / max(a_head.height, 1))) * 3.0)
            lex_sim = max(_lex_overlap(o_item.head_text, ai.tail_text) for ai in a_items)
            cont_bonus = 0.10 if any(_ends_abruptly(ai) for ai in a_items) else 0.0
            pno_bonus = 0.30 if (tot is not None and o_item.explicit_page_total == tot) else 0.0
            hint_bonus = 0.45 if (parent_hints and any(h in str(anc.get("anchor_title") or "") for h in parent_hints)) else 0.0
            year_bonus = 0.25 if (o_year and a_year and o_year == a_year) else 0.0

            if embeddings is not None:
                sc = 0.42 * emb_sim + 0.22 * col_sim + 0.08 * ar_sim + 0.08 * lex_sim + cont_bonus + pno_bonus + hint_bonus + year_bonus
            else:
                sc = 0.38 * col_sim + 0.18 * ar_sim + 0.22 * lex_sim + cont_bonus + pno_bonus + hint_bonus + year_bonus
            scored.append((sc, anc))

        scored.sort(key=lambda x: x[0], reverse=True)
        if not scored:
            orph["needs_review"] = True
            anchors.append(orph)
            continue

        best_sc, best_anc = scored[0]
        second_sc = scored[1][0] if len(scored) > 1 else 0.0
        is_ambig = (best_sc < attach_threshold + 0.12) or ((best_sc - second_sc) < ambiguous_margin)

        if is_ambig and len(scored) >= 1 and not parent_hints:
            # 标记给 L4 Qwen3-4B 裁决（保留 top-5 候选份）
            l4_tasks.append(
                {
                    "orphan_anon_id": o_item.anon_id,
                    "candidate_cluster_ids": [a["cluster_id"] for _, a in scored[:5]],
                    "fallback_best_cluster_id": best_anc["cluster_id"] if best_sc >= attach_threshold else None,
                    "best_score": round(best_sc, 4),
                    "second_score": round(second_sc, 4),
                }
            )
            orph["needs_review"] = True
            orph["ambiguous_attach"] = True

        if best_sc >= attach_threshold:
            best_anc["members"].append(o_item.anon_id)
            best_anc["ordered_anon_ids"].append(o_item.anon_id)
            best_anc["l1_locked"] = False
            if is_ambig:
                best_anc["needs_review"] = True
        else:
            orph["needs_review"] = True
            anchors.append(orph)

    for idx, c in enumerate(anchors):
        if not c["cluster_id"].startswith("doc_"):
            c["old_cluster_id"] = c["cluster_id"]
            c["cluster_id"] = f"doc_{idx:03d}"
    # 同步刷新 l4_tasks 里的 cluster_id 映射
    old_to_new = {c.get("old_cluster_id"): c["cluster_id"] for c in anchors if c.get("old_cluster_id")}
    for t in l4_tasks:
        t["candidate_cluster_ids"] = [old_to_new.get(cid, cid) for cid in t["candidate_cluster_ids"]]
        if t["fallback_best_cluster_id"]:
            t["fallback_best_cluster_id"] = old_to_new.get(t["fallback_best_cluster_id"], t["fallback_best_cluster_id"])
    for c in anchors:
        c.pop("old_cluster_id", None)
    return anchors, l4_tasks


def apply_l4_attach_decisions(
    anon_items: list[AnonPageInput],
    clusters: list[dict[str, Any]],
    l4_tasks: list[dict[str, Any]],
    attach_fn: Callable[[dict[str, Any], list[dict[str, Any]]], Optional[str]],
) -> list[dict[str, Any]]:
    """真正执行 L4 Qwen3-4B 歧义续页归属精判，纠正 L2 纯向量误吸！"""
    if not l4_tasks:
        return clusters
    item_by_id = {it.anon_id: it for it in anon_items}
    work = copy.deepcopy(clusters)

    for task in l4_tasks:
        oid = task["orphan_anon_id"]
        o_item = item_by_id.get(oid)
        if not o_item:
            continue
        # 收集候选份卡（不含自身目前所在份中的自身）
        cand_cards = []
        valid_cids = set(task["candidate_cluster_ids"])
        for c in work:
            if c["cluster_id"] not in valid_cids:
                continue
            other_mids = [m for m in c["members"] if m != oid]
            if not other_mids:
                continue
            head_it = item_by_id[other_mids[0]]
            tail_it = item_by_id[other_mids[-1]]
            cand_cards.append(
                {
                    "cluster_id": c["cluster_id"],
                    "anchor_title": c.get("anchor_title"),
                    "year_tag": c.get("year_tag"),
                    "page_count": len(other_mids),
                    "head_summary": head_it.head_text,
                    "tail_summary": tail_it.tail_text,
                }
            )
        if not cand_cards:
            continue
        o_card = {
            "anon_id": o_item.anon_id,
            "merged_title": o_item.merged_title,
            "explicit_page_no": o_item.explicit_page_no,
            "explicit_page_total": o_item.explicit_page_total,
            "head_text": o_item.head_text,
            "tail_text": o_item.tail_text,
        }
        decision = attach_fn(o_card, cand_cards)
        if not decision:
            continue
        # 先从原簇移出 oid
        for c in work:
            if oid in c["members"]:
                c["members"] = [m for m in c["members"] if m != oid]
                c["ordered_anon_ids"] = [m for m in c["ordered_anon_ids"] if m != oid]
        work = [c for c in work if c["members"]]

        if decision == "NEW_DOC":
            work.append(
                {
                    "cluster_id": f"doc_l4_{len(work):03d}",
                    "anchor_title": o_item.merged_title,
                    "anchor_title_key": _normalize_title_base(o_item.merged_title),
                    "year_tag": _extract_year_anchor(o_item),
                    "explicit_page_total": o_item.explicit_page_total,
                    "members": [oid],
                    "ordered_anon_ids": [oid],
                    "needs_review": False,
                    "order_source": "l4_llm_split",
                }
            )
        else:
            for c in work:
                if c["cluster_id"] == decision:
                    c["members"].append(oid)
                    c["ordered_anon_ids"].append(oid)
                    c["order_source"] = "l4_llm_attach"
                    c["needs_review"] = False
                    break
    return work


# ==============================================================================
# L3（Reranker 邻接矩阵 + 精确页序求解）
# ==============================================================================

def _solve_order(
    member_ids: list[str],
    trans: dict[tuple[str, str], float],
    item_by_id: dict[str, AnonPageInput],
) -> tuple[list[str], float, bool]:
    k = len(member_ids)
    if k <= 1:
        return list(member_ids), 1.0, False

    def score_seq(seq: list[str]) -> float:
        tot = 0.0
        f, la = item_by_id[seq[0]], item_by_id[seq[-1]]
        if f.explicit_page_no == 1:
            tot += 2.0
        if not _looks_like_continuation_or_body(f.merged_title):
            tot += 0.8
        if _CLOSING_RE.search(la.tail_text[-80:]):
            tot += 0.5
        if la.explicit_page_total and la.explicit_page_no == la.explicit_page_total:
            tot += 1.5
        for i in range(k - 1):
            a, b = item_by_id[seq[i]], item_by_id[seq[i + 1]]
            s = trans.get((seq[i], seq[i + 1]), 0.0)
            if a.explicit_page_no is not None and b.explicit_page_no is not None:
                s += 3.0 if b.explicit_page_no == a.explicit_page_no + 1 else (-3.0 if b.explicit_page_no <= a.explicit_page_no else 0.0)
            s += 0.20 if _section_rank(b) >= _section_rank(a) else -0.25
            tot += s
        return tot

    if k <= 7:
        best = max((list(p) for p in itertools.permutations(member_ids)), key=score_seq)
    else:
        best = list(member_ids)
        best_sc = -1e9
        for st in member_ids:
            rem = [m for m in member_ids if m != st]
            cur = [st]
            while rem:
                nx = max(rem, key=lambda x: trans.get((cur[-1], x), 0.0))
                cur.append(nx)
                rem.remove(nx)
            sc = score_seq(cur)
            if sc > best_sc:
                best_sc, best = sc, cur
    edges = [trans.get((best[i], best[i + 1]), 0.5) for i in range(k - 1)]
    min_e = min(edges) if edges else 1.0
    return best, round(float(min_e), 4), (min_e < 0.45)


def run_l3_rerank_clusters(
    anon_items: list[AnonPageInput],
    clusters: list[dict[str, Any]],
    reranker: Optional[OnnxRerankerV2] = None,
) -> list[dict[str, Any]]:
    assert_no_leakage(anon_items)
    item_by_id = {it.anon_id: it for it in anon_items}
    out: list[dict[str, Any]] = []
    for c in clusters:
        nc = copy.deepcopy(c)
        mids = list(nc["members"])
        if len(mids) <= 1:
            nc["ordered_anon_ids"] = mids
            nc["min_edge_score"] = 1.0
            out.append(nc)
            continue

        pnos = [item_by_id[m].explicit_page_no for m in mids]
        if all(p is not None for p in pnos) and len(set(pnos)) == len(pnos):
            nc["ordered_anon_ids"] = sorted(mids, key=lambda m: int(item_by_id[m].explicit_page_no or 0))
            nc["min_edge_score"] = 1.0
            nc["order_source"] = "explicit_page_no"
            out.append(nc)
            continue

        non_none = [int(p) for p in pnos if p is not None]
        if len(non_none) == len(mids) - 1 and len(set(non_none)) == len(non_none):
            missing = set(range(1, len(mids) + 1)) - set(non_none)
            if len(missing) == 1:
                fill = next(iter(missing))
                nc["ordered_anon_ids"] = sorted(mids, key=lambda m: int(item_by_id[m].explicit_page_no) if item_by_id[m].explicit_page_no is not None else fill)
                nc["min_edge_score"] = 0.95
                nc["order_source"] = "explicit_page_no_single_missing"
                out.append(nc)
                continue

        pkeys, ptxts = [], []
        for a in mids:
            for b in mids:
                if a == b:
                    continue
                pkeys.append((a, b))
                p_a, p_b = item_by_id[a], item_by_id[b]
                ptxts.append(
                    (f"前页:{p_a.merged_title or '无'}；尾:{p_a.tail_text[-180:]}", f"后页:{p_b.merged_title or '无'}；首:{p_b.head_text[:180]}")
                )
        trans: dict[tuple[str, str], float] = {}
        if reranker is not None:
            for key, sc in zip(pkeys, reranker.score_pairs(ptxts)):
                trans[key] = sc
            src = "reranker_matrix"
        else:
            for (a_id, b_id), (qt, dt) in zip(pkeys, ptxts):
                trans[(a_id, b_id)] = _lex_overlap(qt, dt)
            src = "heuristic_fallback"
        ordered, min_e, low = _solve_order(mids, trans, item_by_id)
        nc["ordered_anon_ids"] = ordered
        nc["min_edge_score"] = min_e
        nc["order_source"] = src
        if low:
            nc["needs_review"] = True
        out.append(nc)
    return out
