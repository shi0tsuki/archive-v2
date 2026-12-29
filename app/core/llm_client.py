# -*- coding: utf-8 -*-
"""V2.0 Qwen3-4B-Instruct-2507 llama-server 生命周期管理与整份合并送审客户端。

固化 P0 实测最优参数：
- 模型：Qwen3-4B-Instruct-2507-Q4_K_M.gguf
- 启动：-ngl 99 -c 24576 -np 4 -ctk q8_0 -ctv q8_0 -b 1024 -ub 512 --flash-attn on --cache-reuse 256 --kv-unified --jinja --metrics
- 采样：temperature=0.1, presence_penalty=0.0, max_tokens=1536
- Schema：已修 [0-9] 正则与 maxItems=12（消除 gbnf 警告与目录截断）
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

from .paths import get_paths, resolve_model_path


SHARED_SYSTEM_PROMPT = """你是资深干部人事档案整理与分类审核专家。请严格依据 2018 年《干部人事档案工作条例》第十九条及本单位默认国标细则，对输入的**整份档案材料**（可能包含多页，已按首尾顺序拼接）进行单轮精判，并严格按 JSON Schema 输出结果，禁止输出任何额外解释文本。

【一、十大类归档标准（category_no 取 1~10 或 "EXCLUDE"）】
1. 履历类材料：干部履历表、职工履历表/登记表、教师履历表、人员登记表、在校学生登记表、更改姓名材料、居民身份证复印件、常住人口登记卡等。
2. 自传类材料：仅包含“自传”“干部自传”“个人自传”“学生自传”“小传”“小史”等（2字“自传”必归第2类；“党性分析”“对照检查”“思想汇报”必剔除）。
3. 考核鉴定类材料：教师/实验人员/干部年度考核登记表、试用期满考核表、聘期/平时/专项考核、工作鉴定、自我鉴定、公务员录用考察材料、挂职锻炼/援派材料、民主评议等。
4. 学历学位、职业资格/职称、科研学术、培训类材料（必须输出 sub_category）：
   - 4-1 学历学位材料：毕业证、学位证、学士学位授予证明、高中/高等学校毕业生登记表、学业成绩表/成绩单、学籍表、学历证书电子注册备案表等。
   - 4-2 职业（执业）资格和评（聘）专业技术职务（职称）材料：专业技术职务任职资格认定表/申报表、职称评审表、聘任审批表、职业/教师资格证书、普通话等级证书、全国计算机等级考试合格证书等。
   - 4-3 反映科研学术水平的材料：科研成果、著作、论文、专利、院士材料等。
   - 4-4 培训材料：公务员初任培训登记表、继续教育登记表、岗位技能培训结业登记表、因公外出学习培训审批表、党校结业证书等。
5. 政审、审计与审核类材料：政治审查材料、入党政审、干部专项审核表、干部基本信息审核认定表、干部人事档案任前审核登记表、工龄计算审核表、经济责任审计、廉洁情况意见、审查结论等。【角标优先铁律】：左上/右上角标含“审查专用”的干部任免审批表强制归第 5 类！
6. 党团类材料：入党/入团志愿书、入党/入团申请书、转正申请书、入党积极分子培养教育考察登记表、推荐优秀团员入党表、党员/团员登记表、民主党派材料、恢复/取消党籍等。【谈话区分铁律】：同他人针对入党人的谈话归第 6 类；同本人谈话记录必须剔除！
7. 表彰奖励类材料：奖状、荣誉证书、公务员奖励审批表/证书、表彰奖励审批表、优秀毕业生/学生干部、三好学生、嘉奖、记功、通报表扬、先进工作者、先进事迹材料、奖学金等。
8. 违规违纪违法处理处分类材料：党纪/政务处分决定、通报批评决定、诫勉谈话记录、解除通报批评/诫勉影响期说明、组织处理、刑事判决书/裁定书、免予处分、甄别复查结论等。
9. 工资、任免、出国（境）和会议代表类材料（必须输出 sub_category）：
   - 9-1 工资待遇材料：职工/公务员工资变动审批表、职务工资变动登记表、工资级别登记表、调资/套改审批表、社会保险等。
   - 9-2 任免、聘用、录用、调动材料：干部任免审批表（非“审查专用”）、公务员录用审批表、公务员登记表、聘用合同书/劳动合同书、任免呈报表、职级晋升、续聘/退离休审批表、调任/遴选/选调等。
   - 9-3 出国（境）材料：因公临时出国（境）审批表等。
   - 9-4 党代会、人代会、政协等会议代表材料：代表大会代表登记表、党代表/人大代表/政协委员相关材料等。
10. 其他可供组织参考的材料：全国高校就业通知书、毕业生就业报到证/派遣证、职工/公务员健康体检表、体检报告、干部档案转递通知单/档案转移单、工作调动介绍信、永久/长期居留材料等。

【二、业务剔除隔离池（is_excluded=true, category_no="EXCLUDE", sub_category=null）】
严禁误杀正常归档件（如学历学位证明、奖励证书、培训登记表、出国/任免审批表、入党志愿书、劳动合同书、诫勉谈话均属正常归档件！）。仅以下明确非归档件剔除，且 exclude_reason 用简短一句话说明：
- 思想汇报、党性分析材料、对照检查材料
- 结婚证、子女出生医学证明、日常门诊病历、个人生活账单（电费催缴单）、增值税发票、工作证复印件
- 同本人谈话 / 本人谈话记录
- 投票、选票、选举票决过程材料、综合审查、综合考察
- 干部人事档案目录（目录页非正文）、集体工资代发清单、日常例会通知/周例会记录、个人备忘录/便条、单位工程公文/征收土地协议/脱贫户业务调查表/群众来访登记表、报纸打印稿
- 类目标题分隔页/卷内分类封面页（整页仅印有“第X类/XX类材料”等类目标题，无具体个人档案正文内容）
- 作废件、草稿（含“个人简历（草稿）”）、重份件、空白废页

【三、整份材料落款日期提取铁律】
1. 务必优先查看输入末尾页脚/审批签章区的最终落款日期（如“公司领导审批”“市财政局意见”“镇党委意见”“审核结论盖章”“自传人落款”）。
2. date_candidates 最多列出 12 个关键日期（优先 final_approval/hr/department/meeting/execution，忽略 birth 出生日期和冗长简历列表）。
3. document_date 选定优先级：final_approval（领导最终审批/末尾落款）> hr > department > meeting > execution > other，严格排除 birth。"""


def build_material_prompt(
    title: str,
    corner_badges: list[str],
    page_texts: list[str],
    *,
    max_total_chars: int = 3200,
    head_keep_chars: int = 1800,
    tail_keep_chars: int = 1200,
) -> str:
    """将整份材料（1..N 页）智能首尾拼接为送审 Prompt，保证首页抬头与末页落款 100% 可见。"""
    n_pages = len(page_texts)
    parts = [f"--- [第 {i + 1}/{n_pages} 页] ---\n{(t or '').strip()}" for i, t in enumerate(page_texts)]
    joined = "\n\n".join(parts)
    if len(joined) > max_total_chars:
        head = joined[:head_keep_chars]
        tail = joined[-tail_keep_chars:]
        joined = f"{head}\n\n...（中间正文已省略以保留首尾完整）...\n\n{tail}"
    badges = "、".join(corner_badges) if corner_badges else "无"
    return (
        f"【材料页数】：共 {n_pages} 页\n"
        f"【角标区】：{badges}\n"
        f"【首页合并标题】：{title or '（无明显大标题）'}\n"
        f"【整份材料 OCR 文本（首尾完整）】：\n{joined}\n"
        f"请输出符合 JSON Schema 的判别结果。"
    )


def load_v2_schema() -> dict[str, Any]:
    with get_paths()["schema_json"].open("r", encoding="utf-8") as f:
        return json.load(f)


def validate_json(payload: dict[str, Any], schema: dict[str, Any]) -> tuple[bool, Optional[str]]:
    try:
        import jsonschema  # type: ignore

        jsonschema.validate(instance=payload, schema=schema)
        return True, None
    except Exception as exc:
        return False, str(exc)


class Qwen3Server:
    """Qwen3-4B-Instruct-2507 llama-server 子进程独占管理器。"""

    def __init__(
        self,
        *,
        log_path: Path,
        host: str = "127.0.0.1",
        port: int = 8080,
        ctx_size: int = 24576,
        slots: int = 4,
        batch_size: int = 1024,
        ubatch_size: int = 512,
        cache_reuse: int = 256,
        kv_type: str = "q8_0",
        kv_unified: bool = True,
    ) -> None:
        self.exe = resolve_model_path("llama_server")
        self.model = resolve_model_path("llm_qwen3")
        if not self.exe or not self.model:
            raise FileNotFoundError(f"未找到 llama-server 或 Qwen3-4B 模型: exe={self.exe}, model={self.model}")
        self.log_path = Path(log_path)
        self.host = host
        self.port = port
        self.ctx_size = ctx_size
        self.slots = slots
        self.batch_size = batch_size
        self.ubatch_size = ubatch_size
        self.cache_reuse = cache_reuse
        self.kv_type = kv_type
        self.kv_unified = kv_unified
        self.base_url = f"http://{host}:{port}"
        self._proc: Optional[subprocess.Popen[Any]] = None
        self._log_file: Optional[Any] = None

    def build_command(self) -> list[str]:
        cmd = [
            str(self.exe),
            "-m", str(self.model),
            "-ngl", "99",
            "-c", str(self.ctx_size),
            "-np", str(self.slots),
            "-ctk", self.kv_type,
            "-ctv", self.kv_type,
            "-b", str(self.batch_size),
            "-ub", str(self.ubatch_size),
            "--host", self.host,
            "--port", str(self.port),
            "--flash-attn", "on",
            "--cache-reuse", str(self.cache_reuse),
            "--jinja",
            "--metrics",
        ]
        if self.kv_unified and self.slots > 1:
            cmd.append("--kv-unified")
        return cmd

    def start(self, timeout_s: float = 120.0) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_file = self.log_path.open("w", encoding="utf-8", errors="replace")
        self._proc = subprocess.Popen(
            self.build_command(),
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            cwd=str(self.exe.parent),
        )
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._proc.poll() is not None:
                self._close_log()
                tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
                raise RuntimeError(f"llama-server 提前退出 code={self._proc.returncode}:\n{tail}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/health", timeout=2.0) as resp:
                    if resp.status == 200 and json.loads(resp.read().decode("utf-8")).get("status") == "ok":
                        return
            except Exception:
                pass
            time.sleep(0.5)
        self.stop()
        raise TimeoutError(f"llama-server 启动超时 ({timeout_s}s)")

    def _close_log(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.flush()
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=10.0)
            except Exception:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=5.0)
                except Exception:
                    pass
            self._proc = None
        self._close_log()

    def __enter__(self) -> "Qwen3Server":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def call_json_chat(
    base_url: str,
    user_content: str,
    *,
    schema: dict[str, Any],
    system_prompt: str = SHARED_SYSTEM_PROMPT,
    schema_name: str = "archive_cls_v2",
    temperature: float = 0.1,
    presence_penalty: float = 0.0,
    max_tokens: int = 1536,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    body = {
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": temperature,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": presence_penalty,
        "repeat_penalty": 1.0,
        "max_tokens": max_tokens,
        "cache_prompt": True,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        },
    }
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            rj = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "error": str(exc), "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

    content = str(((rj.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    parsed: Optional[dict[str, Any]] = None
    schema_ok = False
    schema_err: Optional[str] = None
    try:
        parsed = json.loads(content)
        schema_ok, schema_err = validate_json(parsed, schema)
    except Exception as exc:
        schema_err = str(exc)
    return {
        "ok": True,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "raw_content": content,
        "parsed": parsed,
        "schema_ok": schema_ok,
        "schema_error": schema_err,
        "finish_reason": (rj.get("choices") or [{}])[0].get("finish_reason"),
        "timings": rj.get("timings") or {},
    }


def call_l4_attach_decision(
    base_url: str,
    orphan_card: dict[str, Any],
    candidate_cards: list[dict[str, Any]],
) -> Optional[str]:
    """L4 歧义续页归属裁决：仅传匿名 anon_id 与纯文本摘要，返回应归属的 candidate cluster_id 或 'NEW_DOC'。"""
    valid_ids = [c["cluster_id"] for c in candidate_cards] + ["NEW_DOC"]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["target_cluster_id", "confidence"],
        "properties": {
            "target_cluster_id": {"type": "string", "enum": valid_ids},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        },
    }
    cand_lines = []
    for c in candidate_cards:
        cand_lines.append(
            f"- [{c['cluster_id']}] 标题: {c.get('anchor_title') or '无'} | 年度: {c.get('year_tag') or '未知'} | "
            f"页数: {c.get('page_count', 1)} | 首页首部: {c.get('head_summary', '')[:110]} | 尾页尾部: {c.get('tail_summary', '')[:110]}"
        )
    user = (
        f"【待归属匿名页 {orphan_card['anon_id']}】\n"
        f"标题: {orphan_card.get('merged_title') or '无'} | 显式页码: {orphan_card.get('explicit_page_no')}/{orphan_card.get('explicit_page_total')}\n"
        f"页首内容: {orphan_card.get('head_text', '')[:200]}\n"
        f"页尾内容: {orphan_card.get('tail_text', '')[:200]}\n\n"
        f"【同人候选份列表】\n" + "\n".join(cand_lines) + "\n\n"
        "请判断该待归属页应续接进哪一份材料（例如某登记表/成绩表的审批审核意见页应续接进对应主表，而非无关类别；"
        "从属副标题如《入党志愿》《支部大会决议》应续接进对应主志愿书）。若它是完全独立的新材料，请返回 NEW_DOC。"
    )
    res = call_json_chat(
        base_url,
        user,
        schema=schema,
        schema_name="l4_attach",
        system_prompt="你是干部档案拆份重构专家。严格依据语义衔接、表单前后结构及文种关系判断匿名续页归属。",
        max_tokens=128,
        timeout_s=60.0,
    )
    if res.get("ok") and res.get("schema_ok") and isinstance(res.get("parsed"), dict):
        tid = str(res["parsed"].get("target_cluster_id"))
        if tid in valid_ids:
            return tid
    return None


def call_l4_order_decision(base_url: str, page_cards: list[dict[str, Any]]) -> Optional[list[str]]:
    """L4 份内歧义页序裁决：仅传匿名 anon_id 与摘要，返回重排后的 anon_id 列表。"""
    valid_ids = [p["anon_id"] for p in page_cards]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ordered_anon_ids"],
        "properties": {"ordered_anon_ids": {"type": "array", "items": {"type": "string"}}},
    }
    lines = [
        f"- [{p['anon_id']}] 标题: {p.get('merged_title') or '无'} | 页码: {p.get('explicit_page_no')}/{p.get('explicit_page_total')} | "
        f"首: {p.get('head_text', '')[:120]} | 尾: {p.get('tail_text', '')[:120]}"
        for p in page_cards
    ]
    user = "请将以下同一份档案材料的匿名页面按正确阅读顺序排列（仅输出 JSON）：\n" + "\n".join(lines)
    res = call_json_chat(
        base_url,
        user,
        schema=schema,
        schema_name="l4_order",
        system_prompt="你是干部档案页序重构专家。依据标题、栏目先验（基本情况→经历→家庭→自述→意见审批）及跨页断句衔接排序。",
        max_tokens=256,
        timeout_s=60.0,
    )
    if res.get("ok") and res.get("schema_ok") and isinstance(res.get("parsed"), dict):
        order = res["parsed"].get("ordered_anon_ids")
        if isinstance(order, list) and set(order) == set(valid_ids) and len(order) == len(valid_ids):
            return [str(x) for x in order]
    return None
