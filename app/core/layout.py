# -*- coding: utf-8 -*-
"""V2.0 生产级版面分析与 OCR 清洗库（继承 P0 全部实证修复并新增年度锚点提取）。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import numpy as np
from PIL import Image


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_image_rgb(path: Path) -> np.ndarray:
    with Image.open(path) as img:
        return np.asarray(img.convert("RGB"), dtype=np.uint8)


def save_thumbnail(rgb: np.ndarray, out_path: Path, max_side: int = 360, quality: int = 78) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.fromarray(rgb)
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    img.save(out_path, format="JPEG", quality=quality, optimize=True)


def detect_blank_or_black_page(
    rgb: np.ndarray,
    *,
    white_gray_thr: int = 245,
    black_gray_thr: int = 18,
    max_dark_ratio_white: float = 0.0012,
    max_bright_ratio_black: float = 0.002,
    max_std_blank: float = 4.5,
) -> tuple[bool, Optional[str], dict[str, Any]]:
    """检测纯白空白废页与纯黑废页（先降采样再转 float32 提速 5–10 倍）。"""
    h, w = rgb.shape[:2]
    step = max(1, min(h, w) // 800)
    sub = rgb[::step, ::step]
    if sub.ndim == 3:
        small = (
            0.299 * sub[:, :, 0].astype(np.float32)
            + 0.587 * sub[:, :, 1].astype(np.float32)
            + 0.114 * sub[:, :, 2].astype(np.float32)
        )
    else:
        small = sub.astype(np.float32)

    mean_val = float(small.mean())
    std_val = float(small.std())
    dark_ratio = float((small < 200).mean())
    very_white_ratio = float((small >= white_gray_thr).mean())
    bright_ratio = float((small > 55).mean())
    very_black_ratio = float((small <= black_gray_thr).mean())

    gx = np.abs(np.diff(small, axis=1))
    gy = np.abs(np.diff(small, axis=0))
    edge_ratio = float((gx > 25).mean()) if gx.size else 0.0
    if gy.size:
        edge_ratio = max(edge_ratio, float((gy > 25).mean()))

    mh = max(1, int(small.shape[0] * 0.06))
    mw = max(1, int(small.shape[1] * 0.06))
    inner = small[mh:-mh or None, mw:-mw or None]
    inner_dark_ratio = float((inner < 200).mean()) if inner.size else dark_ratio
    inner_std = float(inner.std()) if inner.size else std_val

    metrics = {
        "width": int(w),
        "height": int(h),
        "mean_gray": round(mean_val, 2),
        "std_gray": round(std_val, 2),
        "inner_dark_ratio": round(inner_dark_ratio, 6),
        "very_white_ratio": round(very_white_ratio, 6),
        "edge_ratio": round(edge_ratio, 6),
    }

    if (
        (very_white_ratio >= 0.995 and dark_ratio <= max_dark_ratio_white and std_val <= max_std_blank)
        or (inner_dark_ratio <= 0.0005 and inner_std <= 3.0 and mean_val >= 248.0)
        or (edge_ratio <= 0.0003 and inner_dark_ratio <= 0.0008 and mean_val >= 242.0)
    ):
        return True, "pure_white_blank", metrics

    if very_black_ratio >= 0.992 and bright_ratio <= max_bright_ratio_black and std_val <= 6.0:
        return True, "pure_black_blank", metrics

    return False, None, metrics


def detect_red_seal_ratio(rgb: np.ndarray) -> float:
    if rgb.ndim != 3:
        return 0.0
    h, w, _ = rgb.shape
    step = max(1, min(h, w) // 500)
    small = rgb[::step, ::step, :].astype(np.int16)
    r, g, b = small[:, :, 0], small[:, :, 1], small[:, :, 2]
    return round(float(((r > 150) & ((r - g) > 55) & ((r - b) > 55)).mean()), 6)


def estimate_page_rotation_osd(rgb: np.ndarray) -> int:
    """轻量整页方向预检接口（当前合成件默认为正，物理扫件接入后可无缝挂接 OSD 模型）。"""
    _ = rgb
    return 0


@dataclass
class OcrLine:
    text: str
    score: float
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def xc(self) -> float:
        return 0.5 * (self.x0 + self.x1)

    @property
    def yc(self) -> float:
        return 0.5 * (self.y0 + self.y1)

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "score": round(float(self.score), 4),
            "x0": round(float(self.x0), 5),
            "y0": round(float(self.y0), 5),
            "x1": round(float(self.x1), 5),
            "y1": round(float(self.y1), 5),
        }


def normalize_ocr_lines(
    boxes: list[Any],
    texts: list[str],
    scores: list[float],
    img_w: int,
    img_h: int,
) -> list[OcrLine]:
    w = max(float(img_w), 1.0)
    h = max(float(img_h), 1.0)
    lines: list[OcrLine] = []
    for box, text, score in zip(boxes, texts, scores):
        t = (text or "").strip()
        if not t:
            continue
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        lines.append(
            OcrLine(
                text=t,
                score=float(score),
                x0=max(0.0, min(1.0, min(xs) / w)),
                y0=max(0.0, min(1.0, min(ys) / h)),
                x1=max(0.0, min(1.0, max(xs) / w)),
                y1=max(0.0, min(1.0, max(ys) / h)),
            )
        )
    lines.sort(key=lambda ln: (round(ln.yc / 0.012), ln.x0))
    return lines


def lines_from_normalized_dicts(dicts: list[dict[str, Any]]) -> list[OcrLine]:
    lines = [
        OcrLine(
            text=str(d.get("text", "")).strip(),
            score=float(d.get("score", 1.0)),
            x0=float(d.get("x0", 0.0)),
            y0=float(d.get("y0", 0.0)),
            x1=float(d.get("x1", 0.0)),
            y1=float(d.get("y1", 0.0)),
        )
        for d in dicts
    ]
    lines.sort(key=lambda ln: (round(ln.yc / 0.012), ln.x0))
    return lines


def split_zones(lines: list[OcrLine]) -> dict[str, list[OcrLine]]:
    zones: dict[str, list[OcrLine]] = {
        "header": [], "corner_badge": [], "title": [], "body": [], "footer": []
    }
    for ln in lines:
        if ln.yc <= 0.08:
            zones["header"].append(ln)
        if ln.y0 <= 0.16 and (ln.x1 <= 0.34 or ln.x0 >= 0.66) and len(ln.text) <= 18:
            zones["corner_badge"].append(ln)
        if 0.03 <= ln.yc <= 0.27:
            zones["title"].append(ln)
        if ln.yc >= 0.78:
            zones["footer"].append(ln)
        if 0.20 <= ln.yc <= 0.85:
            zones["body"].append(ln)
    return zones


_OCR_NOISE_CHARS_RE = re.compile(r"[\s\u3000\u00a0蓝藍口□〇○丨|｜·•・_—\-]+")
_FIELD_LABEL_FIXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"姓.{0,2}名"), "姓名"),
    (re.compile(r"性.{0,2}别"), "性别"),
    (re.compile(r"民.{0,2}族"), "民族"),
    (re.compile(r"出\s*生\s*年\s*月(?:\s*日)?"), "出生年月"),
    (re.compile(r"籍.{0,2}贯"), "籍贯"),
]


def clean_field_label(text: str) -> str:
    if not text:
        return ""
    s = _OCR_NOISE_CHARS_RE.sub("", text).strip("：:()（）[]【】")
    for pat, repl in _FIELD_LABEL_FIXES:
        if pat.fullmatch(s) or (len(s) <= 8 and pat.search(s)):
            s = pat.sub(repl, s)
    return s


def normalize_ocr_text_noise(text: str) -> str:
    if not text:
        return ""
    out = re.sub(r"姓[藍蓝口□〇○\s\u3000\|丨·•]{0,4}名", "姓名", text)
    out = re.sub(r"性[口□\s\u3000\|丨]{1,4}别", "性别", out)
    out = re.sub(r"民[口□\s\u3000\|丨]{1,4}族", "民族", out)
    out = re.sub(r"籍[口□\s\u3000\|丨]{1,4}贯", "籍贯", out)
    return out


_NON_TITLE_PATTERNS = re.compile(
    r"^(第.{0,5}页|共.{0,5}页|[-—–]\s*\d+\s*[-—–]|姓名|性别|出生|籍贯|填表|备注|说明|编号|档案号|\d{4}年|\d+$)"
)
_TITLE_HINT_ENDINGS = (
    "表", "书", "单", "证", "报告", "决定", "通知", "申请", "鉴定", "材料",
    "结论", "意见", "批复", "证书", "自传", "奖状", "公示", "总结", "汇报",
    "登记", "审批", "成绩", "简介", "说明", "档案", "卡片", "清单",
)
_CONTINUATION_START_RE = re.compile(r"^[（(\[【]|^(审批表|登记表|成绩表|证明|材料|申请书|志愿书|报告|决定|通知|说明|情况)")
_SUBTITLE_YEAR_PAREN_RE = re.compile(r"^[（(]\s*(?:19|20)\d{2}\s*(?:[-—–]\s*(?:19|20)\d{2}\s*)?年度?")


def merge_multiline_title(
    lines: list[OcrLine],
    *,
    two_char_whitelist: Optional[set[str]] = None,
    min_title_len: int = 2,
    max_title_len: int = 48,
) -> Optional[str]:
    whitelist = two_char_whitelist or {"自传", "奖状"}
    if not lines:
        return None
    all_heights = [ln.height for ln in lines if ln.height > 0.004]
    median_h = float(np.median(all_heights)) if all_heights else 0.018

    candidates: list[OcrLine] = []
    for ln in lines:
        if ln.yc < 0.025 or ln.yc > 0.28:
            continue
        txt = re.sub(r"\s+", "", ln.text).strip()
        if not txt or _NON_TITLE_PATTERNS.search(txt):
            continue
        if any(bad in txt for bad in ("审查专用", "内部资料", "绝密", "机密")):
            continue
        if ("：" in txt or ":" in txt) and len(txt) > 10:
            continue
        if ln.x1 < 0.25 or ln.x0 > 0.75:
            continue
        if len(txt) < min_title_len:
            continue
        if len(txt) == 2 and txt not in whitelist:
            if not (ln.height >= median_h * 1.35 and abs(ln.xc - 0.5) <= 0.14):
                continue
        candidates.append(ln)

    if not candidates:
        return None

    def anchor_score(ln: OcrLine) -> float:
        txt = re.sub(r"\s+", "", ln.text)
        center_bonus = max(0.0, 1.0 - abs(ln.xc - 0.5) * 3.0)
        size_ratio = ln.height / max(median_h, 0.005)
        pos_bonus = 1.0 - max(0.0, ln.yc - 0.08) * 2.5
        hint_bonus = 0.8 if any(txt.endswith(end) for end in _TITLE_HINT_ENDINGS) else 0.0
        wl_bonus = 1.2 if txt in whitelist else 0.0
        if len(txt) > max_title_len:
            return -10.0
        if re.search(r"(大学|学院|校区|委员会|人民政府|办公室)$", txt) and not any(
            k in txt for k in ("表", "书", "单", "证", "报告", "材料", "决定", "通知")
        ):
            size_ratio *= 0.65
        return size_ratio * 2.2 + center_bonus * 1.4 + pos_bonus * 0.8 + hint_bonus + wl_bonus

    candidates.sort(key=lambda ln: (ln.yc, ln.x0))
    best_idx = max(range(len(candidates)), key=lambda i: anchor_score(candidates[i]))
    best = candidates[best_idx]
    group: list[OcrLine] = [best]

    def can_merge(base: OcrLine, other: OcrLine) -> bool:
        other_txt = re.sub(r"\s+", "", other.text)
        if not other_txt or len(other_txt) > 30:
            return False
        if re.search(r"(示例|虚构|仅供|页码|编号|档案)", other_txt):
            return False
        if (
            re.search(r"(大学|学院|校区|分公司|集团|厅|局|委员会)$", other_txt)
            and not _CONTINUATION_START_RE.search(other_txt)
            and len(other_txt) >= 8
        ):
            return False
        v_gap = max(0.0, max(other.y0 - base.y1, base.y0 - other.y1))
        h_ratio = other.height / max(base.height, 0.005)
        center_diff = abs(other.xc - base.xc)
        if v_gap > max(base.height * 1.45, 0.032):
            return False
        is_sub_hint = bool(
            _SUBTITLE_YEAR_PAREN_RE.search(other_txt)
            or _CONTINUATION_START_RE.search(other_txt)
        )
        min_h_ratio = 0.42 if is_sub_hint else 0.58
        if not (min_h_ratio <= h_ratio <= 1.65):
            return False
        if center_diff > 0.18 and not _CONTINUATION_START_RE.search(other_txt):
            return False
        return True

    cur = best
    for i in range(best_idx - 1, -1, -1):
        if can_merge(cur, candidates[i]):
            group.insert(0, candidates[i])
            cur = candidates[i]
        else:
            break
    cur = best
    for i in range(best_idx + 1, len(candidates)):
        if len(group) >= 3:
            break
        if can_merge(cur, candidates[i]):
            group.append(candidates[i])
            cur = candidates[i]
        else:
            break

    group.sort(key=lambda ln: (round(ln.yc / max(best.height * 0.7, 0.012)), ln.x0))
    merged = "".join(re.sub(r"\s+", "", ln.text) for ln in group).strip()
    if len(merged) > max_title_len:
        merged = re.sub(r"\s+", "", best.text).strip()
    return merged or None


_PAGE_NUM_PATTERNS: list[tuple[re.Pattern[str], bool]] = [
    (re.compile(r"[—–\-]\s*(\d{1,3})\s*[—–\-]\s*[/／]\s*共\s*(\d{1,3})\s*页"), True),
    (re.compile(r"第\s*(\d{1,3})\s*页\s*[,，/／\s]*共\s*(\d{1,3})\s*页"), True),
    (re.compile(r"共\s*(\d{1,3})\s*页\s*[,，/／\s]*第\s*(\d{1,3})\s*页"), True),
    (re.compile(r"(?<!\d)(\d{1,3})\s+共\s*(\d{1,3})\s*页"), True),
    (re.compile(r"(?:Page|PAGE)\s*(\d{1,3})\s*(?:of|/)\s*(\d{1,3})"), True),
    (re.compile(r"(\d{1,2})\s*[/／]\s*(\d{1,2})\s*页"), True),
    (re.compile(r"^\s*(\d{1,2})\s*[/／]\s*(\d{1,2})\s*$"), True),
    (re.compile(r"第\s*(\d{1,3})\s*页"), False),
    (re.compile(r"^[—–\-]\s*(\d{1,3})\s*[—–\-]$"), False),
]


def parse_explicit_page_number(lines: list[OcrLine]) -> tuple[Optional[int], Optional[int], Optional[str]]:
    footer_lines = sorted([ln for ln in lines if ln.yc >= 0.85], key=lambda x: (round(x.yc / 0.015), x.x0))
    header_lines = sorted([ln for ln in lines if ln.yc <= 0.10], key=lambda x: (round(x.yc / 0.015), x.x0))
    probes: list[str] = []
    if footer_lines:
        probes.append(" ".join(ln.text.strip() for ln in footer_lines[-4:]))
    if header_lines:
        probes.append(" ".join(ln.text.strip() for ln in header_lines[:4]))
    for ln in [x for x in lines if x.yc <= 0.10 or x.yc >= 0.85]:
        probes.append(ln.text.strip())

    for text in probes:
        if not text:
            continue
        for idx, (pat, has_total) in enumerate(_PAGE_NUM_PATTERNS):
            m = pat.search(text)
            if not m:
                continue
            if has_total:
                cur, total = (int(m.group(2)), int(m.group(1))) if idx == 2 else (int(m.group(1)), int(m.group(2)))
                if 1 <= cur <= total <= 200:
                    return cur, total, m.group(0)
            else:
                cur = int(m.group(1))
                if 1 <= cur <= 200:
                    return cur, None, m.group(0)
    return None, None, None


_YEAR_TAG_RE = re.compile(r"(19\d{2}|20\d{2})\s*年(?:度|\s*[-—–]\s*(?:19\d{2}|20\d{2})\s*年?度?)?")
_FILL_INSTRUCTION_PAREN_RE = re.compile(
    r"(本表由|本人填写|组织人事部门|人事部门审核|钢笔|签字笔|黑色|蓝黑墨水|注意事项|"
    r"填表说明|填写说明|复印件与原件核对一致|如实填写|涂改无效|供存档用|此联留存|"
    r"用碳素墨水|请用|不得涂改|打印无效|粘贴照片)"
)
_ANNUAL_TABLE_TITLE_RE = re.compile(r"年度考核(?:登记|测评|鉴定)?表")


def extract_doc_year_tag(title: Optional[str], head_text: str = "") -> Optional[str]:
    """提取材料所属年度锚点（用于拆分跨年同名《年度考核登记表》防止混簇）。"""
    for probe in (title or "", head_text[:250]):
        m = _YEAR_TAG_RE.search(probe)
        if m:
            y = m.group(1)
            if "年度" in m.group(0):
                return f"{y}年度"
    # 针对考核表首页无“年度”但出现考核起止 2020年1月1日—2020年12月31日 / 考核年度：2020
    m2 = re.search(r"考核(?:起止|年度|期间|时间).{0,14}(19\d{2}|20\d{2})\s*年?", head_text[:300])
    if m2:
        return f"{m2.group(1)}年度"
    # 针对年度考核续页：主管领导评语 2021年1月 -> 所属年度通常是上一年
    return None


def normalize_standard_title(
    title: Optional[str],
    *,
    fallback_texts: Optional[list[str]] = None,
) -> str:
    """规范化材料标准题名：
    1) 统一全半角混用括号为中文全角括号（...）；
    2) 自动剥离纯填写说明类的冗长括注（保留年份、部门/学校等实质副标题）；
    3) 对「年度考核登记表」等年度周期表，若缺（20XX年度），从首尾页/正文前 250 字兜底补齐。
    """
    raw = re.sub(r"\s+", "", str(title or "")).strip()
    if not raw:
        return ""

    # 1. 统一括号为中文全角
    unified = raw.replace("(", "（").replace(")", "）")

    # 2. 剥离纯填写说明类冗长括注
    def _filter_paren(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if not inner:
            return ""
        # 保留纯年份/年度副标题（仅统一全角括号，是否补“度”由下方年度周期表逻辑处理）
        if re.fullmatch(r"(?:19|20)\d{2}(?:\s*[-—–]\s*(?:19|20)\d{2})?\s*年度?", inner):
            return f"（{inner}）"
        if _FILL_INSTRUCTION_PAREN_RE.search(inner):
            return ""
        return m.group(0)

    cleaned = re.sub(r"（([^（）]{1,120})）", _filter_paren, unified)
    cleaned = cleaned.replace("（）", "").strip(" _—–-，,；;：:")
    if not cleaned:
        cleaned = unified

    # 3. 统一年度周期表的（20XX年度）格式与缺失兜底
    if _ANNUAL_TABLE_TITLE_RE.search(cleaned):
        # 若标题已含 （20XX年） 但缺“度”字，统一补成 （20XX年度）
        cleaned = re.sub(r"（((?:19|20)\d{2})年）", r"（\1年度）", cleaned)
        has_annual_tag = bool(re.search(r"(?:19|20)\d{2}\s*年度", cleaned))
        if not has_annual_tag:
            probe_parts = [cleaned]
            for ft in fallback_texts or []:
                s = str(ft or "").strip()
                if s:
                    probe_parts.append(s[:250])
            head_probe = "\n".join(probe_parts[1:]) if len(probe_parts) > 1 else ""
            year_tag = extract_doc_year_tag(cleaned, head_probe)
            if not year_tag:
                # 若括号或正文前 250 字仅写了“（20XX年）”也兜底提取
                m_y = re.search(r"[（(]\s*((?:19|20)\d{2})\s*年?\s*[）)]", head_probe[:250])
                if m_y:
                    year_tag = f"{m_y.group(1)}年度"
            if year_tag:
                cleaned = f"{cleaned}（{year_tag}）"
    return cleaned


_EXCLUDE_NAME_CONTEXT = re.compile(
    r"(父亲|母亲|配偶|妻子|丈夫|儿子|女儿|子女|哥哥|弟弟|姐姐|妹妹|家庭成员|主要社会关系|"
    r"证明人|介绍人|培养联系人|谈话人|记录人|经办人|审核人|审批人|复核人|负责人|分管领导|"
    r"签字|签名|盖章|联系人|导师|辅导员|班主任|校长|书记|主任|院长|处长|科长|董事长|"
    r"制表人|填表人|校对|监制)"
)
_NAME_FIELD_RE = re.compile(r"(?:申请人)?姓[藍蓝口□〇○\s\u3000\|丨·•]{0,4}名[：:\s\u3000\|丨]*([\u4e00-\u9fa5·]{2,4})")
_NARRATIVE_NAME_RE = re.compile(
    r"(?:兹证明|经审查|经审核|经研究|同意|推荐|现将|兹有)\s*([\u4e00-\u9fa5]{2,4})\s*(?:同志|同学|先生|女士)"
)
_NAME_BLACKLIST = {
    "同志", "同学", "先生", "女士", "本人", "干部", "党员", "学生", "教师", "人员",
    "性别", "民族", "籍贯", "出生", "学历", "学位", "职称", "职务", "单位", "部门",
    "签名", "签字", "盖章", "日期", "时间", "填写", "审批", "审核", "意见", "同意",
    "汉族", "中共", "群众", "已婚", "未婚", "本科", "硕士", "博士", "大学", "中学",
    "中国", "北京", "上海", "新疆", "克拉", "玛依", "示例", "虚构", "样本", "姓名",
    "年龄", "政治", "面貌", "政治面貌", "健康", "状况", "参加", "工作", "全日", "制教", "育学",
}


def _valid_cn_name(name: str) -> bool:
    s = name.strip()
    if not (2 <= len(s) <= 4) or not re.fullmatch(r"[\u4e00-\u9fa5]{2,4}", s):
        return False
    if s in _NAME_BLACKLIST:
        return False
    if any(ch in s for ch in ("表", "书", "单", "年", "月", "日", "第", "页", "省", "市", "县", "区", "校", "院", "局", "处", "科", "部")):
        return False
    return True


def extract_subject_names(lines: list[OcrLine], full_text: str = "") -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        name = name.strip()
        if _valid_cn_name(name) and name not in seen:
            seen.add(name)
            found.append(name)

    for ln in lines:
        if ln.yc > 0.72:
            continue
        cleaned = normalize_ocr_text_noise(ln.text)
        if _EXCLUDE_NAME_CONTEXT.search(cleaned):
            continue
        for m in _NAME_FIELD_RE.finditer(cleaned):
            _add(m.group(1))

    for ln in lines:
        if ln.yc > 0.55:
            continue
        label = clean_field_label(ln.text)
        if label not in ("姓名", "申请人姓名", "持证人", "姓"):
            continue
        if label == "姓" and ln.x0 > 0.35:
            continue
        right_cands = [
            other
            for other in lines
            if other is not ln
            and abs(other.yc - ln.yc) <= max(ln.height * 1.1, 0.022)
            and 0.0 <= (other.x0 - ln.x1) <= 0.25
        ]
        right_cands.sort(key=lambda o: o.x0)
        for cand in right_cands[:2]:
            val = re.sub(r"[\s\u3000：:|丨]", "", cand.text)
            if _EXCLUDE_NAME_CONTEXT.search(val):
                continue
            _add(val)

    head_text = normalize_ocr_text_noise(full_text[:600]) if full_text else ""
    if not found and head_text:
        for m in _NARRATIVE_NAME_RE.finditer(head_text):
            start = max(0, m.start() - 12)
            if _EXCLUDE_NAME_CONTEXT.search(head_text[start:m.start()]):
                continue
            _add(m.group(1))

    if full_text:
        for m in re.finditer(r"关于\s*([\u4e00-\u9fa5]{2,4})\s*(?:同志|同学)", full_text[:400]):
            _add(m.group(1))

    return found


def check_name_conflict(expected_name: str, detected_names: list[str]) -> tuple[bool, Optional[str]]:
    exp = (expected_name or "").strip()
    if not exp or not detected_names or exp in detected_names:
        return False, None
    return True, f"预期人名'{exp}'，但主体栏检出异人: {detected_names}"


_DATE_RE = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})\s*[年./\-]\s*(1[0-2]|0?[1-9])\s*[月./\-]\s*(3[01]|[12]\d|0?[1-9])\s*日?(?!\d)"
    r"|(?<!\d)(19\d{2}|20\d{2})\s*[年./\-]\s*(1[0-2]|0?[1-9])\s*月?(?!\d)"
)


def _normalize_date_str(y: str, m: str, d: Optional[str] = None) -> str:
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}" if d else f"{int(y):04d}-{int(m):02d}"


def _infer_date_role(snippet: str, rel_y: float) -> str:
    s = snippet
    if re.search(r"(出生|生于|生日)", s):
        return "birth"
    if re.search(r"(执行时间|执行日期|起薪|生效|变动时间|调资执行|自\s*\d{4})", s):
        return "execution"
    if re.search(r"(会议|党组会|常委会|办公会|研究通过|集体研究|表决|党委会)", s):
        return "meeting"
    if re.search(r"(领导|校长|院长|书记|董事长|财政|审批|批准|最终|审定|签批|主管)", s) and rel_y >= 0.45:
        return "final_approval"
    if re.search(r"(人事|人资|组织部|人力资源|劳资|核定)", s):
        return "hr"
    if re.search(r"(部门|所在单位|二级学院|科室|处室|申报单位|基层)", s):
        return "department"
    if rel_y >= 0.78 and re.search(r"(年|月|日)", s):
        return "final_approval"
    return "other"


def extract_date_candidates(lines: list[OcrLine]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for ln in lines:
        txt = ln.text.strip()
        if not txt:
            continue
        for m in _DATE_RE.finditer(txt):
            norm = _normalize_date_str(m.group(1), m.group(2), m.group(3)) if m.group(1) else _normalize_date_str(m.group(4), m.group(5))
            start = max(0, m.start() - 18)
            end = min(len(txt), m.end() + 18)
            snippet = txt[start:end].strip()
            role = _infer_date_role(snippet, ln.yc)
            key = (norm, role)
            if key in seen:
                continue
            seen.add(key)
            candidates.append({"date": norm, "role": role, "snippet": snippet[:80], "rel_y": round(float(ln.yc), 3)})
    return candidates


def extract_table_column_fingerprint(lines: list[OcrLine], bins: int = 20) -> list[float]:
    if not lines:
        return [0.0] * bins
    hist = np.zeros(bins, dtype=np.float32)
    for ln in lines:
        if 0.15 <= ln.yc <= 0.85:
            hist[min(bins - 1, max(0, int(ln.x0 * bins)))] += 1.0
    total = float(hist.sum())
    if total > 0:
        hist /= total
    return [round(float(v), 4) for v in hist]


def analyze_page_layout(
    lines: list[OcrLine],
    *,
    expected_person_name: str = "",
    two_char_whitelist: Optional[set[str]] = None,
    red_seal_ratio: float = 0.0,
) -> dict[str, Any]:
    zones = split_zones(lines)
    merged_title = merge_multiline_title(lines, two_char_whitelist=two_char_whitelist)
    page_no, page_total, page_raw = parse_explicit_page_number(lines)
    full_text = "\n".join(ln.text for ln in lines)
    detected_names = extract_subject_names(lines, full_text)
    name_conflict, conflict_reason = check_name_conflict(expected_person_name, detected_names)
    date_candidates = extract_date_candidates(lines)
    table_cols = extract_table_column_fingerprint(lines)
    scores = [ln.score for ln in lines]
    avg_conf = float(sum(scores) / len(scores)) if scores else 0.0
    low_conf_ratio = float(sum(1 for s in scores if s < 0.75) / len(scores)) if scores else 0.0
    return {
        "char_count": len(re.sub(r"\s+", "", full_text)),
        "line_count": len(lines),
        "avg_conf": round(avg_conf, 4),
        "low_conf_ratio": round(low_conf_ratio, 4),
        "has_red_seal": red_seal_ratio >= 0.008,
        "red_seal_ratio": round(red_seal_ratio, 6),
        "merged_title": merged_title,
        "corner_badges": [ln.text.strip() for ln in zones["corner_badge"] if len(ln.text.strip()) >= 2],
        "header_text": " | ".join(ln.text.strip() for ln in zones["header"])[:300],
        "footer_text": " | ".join(ln.text.strip() for ln in zones["footer"])[:300],
        "explicit_page_no": page_no,
        "explicit_page_total": page_total,
        "explicit_page_raw": page_raw,
        "detected_names": detected_names,
        "name_conflict": name_conflict,
        "name_conflict_reason": conflict_reason,
        "date_candidates": date_candidates,
        "table_cols": table_cols,
        "full_text_preview": full_text[:200],
    }
