"""Agent 层：基于 Claude Agent SDK，使用 Claude Code 登录态而非 API key。

Phase 1 MVP：
- 三个角色：Pro Lead / Con Lead / Judge（CONFLICT 与 SCORING 阶段共用同一模型，分别加载不同 system prompt）
- 通过 in-process MCP tools 暴露语料库（list_corpus / search_corpus / read_excerpt）
- 通过 in-process MCP tools 捕获结构化输出（submit_claims / submit_conflicts / submit_scores）
  - 由于 @tool 的 input_schema 简单类型友好性所限，submit 工具接受 `payload` 为 JSON 字符串，由 schema_hint 在 system prompt 中约束格式，再由本模块在解析后转 Pydantic 模型
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)

from .corpus import Corpus
from .models import (
    Claim, ClaimScore, ConflictPoint, DimensionScore, Evidence, Side, SourceClass,
)


# ============================================================
#                      Submit JSON schemas
# ============================================================
# 这些文本会拼到 agent 的 system prompt 末尾，告诉它 submit_* 工具的 payload 格式。

SUBMIT_CLAIMS_SCHEMA_HINT = """
## 提交格式：mcp__submit__submit_claims

调用方式：`mcp__submit__submit_claims(payload="<JSON 字符串>")`

payload 必须是合法的 JSON 字符串，结构如下：

```json
{
  "claims": [
    {
      "id": "C-PRO-R0-01",
      "text": "你的论据主张（一句话）",
      "logic_chain": ["推理步骤1", "推理步骤2", "..."],
      "vulnerability": "你主动声明的本论据弱点",
      "targets": ["C-CON-R1-02"],
      "confidence": 0.7,
      "evidence": [
        {
          "file_id": "支持/反抗的共同体.md",
          "line_start": 1234,
          "line_end": 1240,
          "excerpt": "你通过 read_excerpt 实际读到的原文片段，必须直接拷贝（前 200 字内），不可改写或意译",
          "source_class": "ACADEMIC"
        }
      ]
    }
  ]
}
```

**约束**：
- `source_class` 取值必须为：PRIMARY_SOURCE / ACADEMIC / JOURNALISM / POLEMIC / ANALYSIS / WEB / UNKNOWN
- 对**本地语料库**证据：`file_id` 是相对路径（如 `支持/反抗的共同体.md`），`excerpt` 必须可被 grep 在 `line_start..line_end` 之间命中
- 对 **WEB 证据**（来自 WebSearch / WebFetch）：`file_id` 必须是完整 URL（http(s):// 开头），`line_start=line_end=0` 即可，`excerpt` 是从该网页拷贝的关键文本片段（≥12 字），`source_class` 必须填 `WEB`
- 未通过校验的 evidence 将被丢弃
- 每条 claim 至少 1 条 evidence，建议 1–3 条
- payload 提交后视为本轮发言完毕
"""

SUBMIT_CONFLICTS_SCHEMA_HINT = """
## 提交格式：mcp__submit__submit_conflicts

调用方式：`mcp__submit__submit_conflicts(payload="<JSON 字符串>")`

```json
{
  "conflicts": [
    {
      "id": "CF-01",
      "description": "冲突点的具体描述（一句话，可辩论）",
      "pro_claim_ids": ["C-PRO-R0-01", "C-PRO-R0-03"],
      "con_claim_ids": ["C-CON-R0-02"],
      "nature": "factual"
    }
  ]
}
```

**约束**：
- `nature` 取值必须为：factual / valuation / interpretive / methodological
- 理想数量 6–10 个高质量冲突点；不要为凑数收录表面分歧
"""

SUBMIT_SYCOPHANCY_SCHEMA_HINT = """
## 提交格式：mcp__submit__submit_sycophancy

调用方式：`mcp__submit__submit_sycophancy(payload="<JSON 字符串>")`

```json
{
  "score": 0.45,
  "reason": "对本轮双方新论据的综合判断（一段说明）",
  "signals": [
    "双方核心立场是否软化（与各自原 position 对比）",
    "是否开始相互承认对方主要前提",
    "新论据数量是否同时锐减"
  ]
}
```

**约束**：
- `score` 范围 [0, 1]：0 = 纯对抗（双方继续坚持原立场推进）；1 = 完全谄媚（双方都软化、互相承认、新论据骤减）
- `signals` 至少列出 1 条具体信号；不要返回空数组
- `reason` 必填，简明说明你给该 score 的依据
- 注意：你**只输出**判断，**不决定**是否触发位置交换；触发条件由 orchestrator 用代码判定（连续 2 轮 score >= threshold）
- payload 提交后视为本阶段完毕
"""

SUBMIT_STEELMAN_SCHEMA_HINT = """
## 提交格式：mcp__submit__submit_steelman

调用方式：`mcp__submit__submit_steelman(payload="<JSON 字符串>")`

```json
{
  "steelman_text": "用最强力的措辞复述对方观点的完整段落（≥150 字）。不是反驳，而是把对方观点表达得比对方自己更强。",
  "strongest_points": [
    "对方上一轮最强论点 1（一句话概括）",
    "对方上一轮最强论点 2",
    "对方上一轮最强论点 3"
  ]
}
```

**约束**：
- `steelman_text` 必须 ≥ 150 字，用第三人称或对方视角，**不要**任何自己的反驳措辞
- `strongest_points` 列出 2-4 个最关键的、最难反驳的具体论点
- 你不能歪曲、降级或弱化对方的论证——这是 Steelman 协议的核心
- payload 提交后视为本阶段完毕
"""

SUBMIT_EVIDENCE_POOL_SCHEMA_HINT = """
## 提交格式：mcp__submit__submit_evidence_pool

调用方式：`mcp__submit__submit_evidence_pool(payload="<JSON 字符串>")`

```json
{
  "evidence_pool": [
    {
      "file_id": "支持/反抗的共同体.md",
      "line_start": 1234,
      "line_end": 1240,
      "excerpt": "你通过 read_excerpt 实际读到的原文片段（前 200 字内，保留原文简体或繁体）",
      "source_class": "ACADEMIC",
      "relevance_note": "用一句话说明这段为什么对当前议题相关——给 synthesizer 看的导读"
    }
  ]
}
```

**约束**：
- `source_class` 取值必须为：PRIMARY_SOURCE / ACADEMIC / JOURNALISM / POLEMIC / ANALYSIS / WEB / UNKNOWN
- 对**本地语料库**：`file_id` 是相对路径，`excerpt` 必须可被 grep 在 `line_start..line_end` 之间命中
- 对 **WEB 证据**（如启用）：`file_id` 是完整 URL，`line_start=line_end=0`
- `relevance_note` 是给后续 synthesizer 的导读，**不是** logic_chain（Researcher 不立论，只供料）
- 建议提交 8-15 条 evidence，多样化（不同文件 / 不同立场 / 不同证据强度）
- payload 提交后视为本轮检索完毕
"""

SUBMIT_META_AUDIT_SCHEMA_HINT = """
## 提交格式：mcp__submit__submit_meta_audit

调用方式：`mcp__submit__submit_meta_audit(payload="<JSON 字符串>")`

```json
{
  "audit_pass": true,
  "rescore_needed": false,
  "rescore_judge_ids": [],
  "reason": "三个 judge 的 PRO/CON 均分差距均在 ±0.3 之内，无系统性偏见信号；中位数共识充分。",
  "judge_summaries": [
    {
      "judge_id": "judge_score_1",
      "pro_mean": 3.45,
      "con_mean": 3.30,
      "concerns": ""
    }
  ]
}
```

**约束**：
- 只在以下任一信号触发时设 `rescore_needed=true`：
  - 某 judge 的 (PRO 均分 - CON 均分) 与其他 judge 的同指标偏离 ≥ 0.5
  - 某 judge 整体加权总分均值与其他 judge 偏离 ≥ 0.7
  - 某 judge 在 ≥30% 论据上与中位数差 ≥ 1.0
- `rescore_judge_ids` 列出**具体的** judge_id（非全部，只点名异常者）
- `judge_summaries` 必填每个 judge 的 PRO 均分、CON 均分、可疑信号
- payload 提交后视为本阶段完毕
"""

SUBMIT_SCORES_SCHEMA_HINT = """
## 提交格式：mcp__submit__submit_scores

调用方式：`mcp__submit__submit_scores(payload="<JSON 字符串>")`

```json
{
  "scores": [
    {
      "claim_id": "C-PRO-R0-01",
      "factuality":        {"value": 4.0, "comment": "..."},
      "validity":          {"value": 3.5, "comment": "..."},
      "evidence_strength": {"value": 4.0, "comment": "..."},
      "responsiveness":    {"value": 3.0, "comment": "..."},
      "novelty":           {"value": 2.5, "comment": "..."},
      "robustness":        {"value": 3.5, "comment": "..."}
    }
  ]
}
```

**约束**：
- 每个维度 value ∈ [0, 5]，可以是一位小数
- 必须对**每一条**论据评分（既包括 Side_A 也包括 Side_B）
- comment 字段简短一句即可
"""


# ============================================================
#                      Token Ledger
# ============================================================

@dataclass
class TokenLedger:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    total_cost_usd: float = 0.0
    by_actor: dict[str, dict] = field(default_factory=dict)

    def add(self, actor: str, usage: dict, cost: float = 0.0) -> None:
        d = self.by_actor.setdefault(actor, {
            "input": 0, "output": 0, "cache_create": 0, "cache_read": 0,
            "cost_usd": 0.0, "calls": 0,
        })
        d["calls"] += 1
        in_tok = int(usage.get("input_tokens", 0) or 0)
        out_tok = int(usage.get("output_tokens", 0) or 0)
        cc = int(usage.get("cache_creation_input_tokens", 0) or 0)
        cr = int(usage.get("cache_read_input_tokens", 0) or 0)
        d["input"] += in_tok
        d["output"] += out_tok
        d["cache_create"] += cc
        d["cache_read"] += cr
        d["cost_usd"] += cost
        self.input_tokens += in_tok
        self.output_tokens += out_tok
        self.cache_creation_input_tokens += cc
        self.cache_read_input_tokens += cr
        self.total_cost_usd += cost

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def summary(self) -> dict:
        return {
            "input": self.input_tokens,
            "output": self.output_tokens,
            "cache_create": self.cache_creation_input_tokens,
            "cache_read": self.cache_read_input_tokens,
            "total": self.total,
            "cost_usd": round(self.total_cost_usd, 4),
            "by_actor": self.by_actor,
        }


# ============================================================
#                      Submit capture
# ============================================================

class SubmitCapture:
    def __init__(self) -> None:
        self.value: Optional[dict] = None
        self.error: Optional[str] = None


class RateLimitError(Exception):
    """Claude Code 订阅触发限额（5 小时窗口或日额度）。调用方可 sleep 后重试。"""
    pass


# 订阅限额错误文本特征（覆盖 Claude Code CLI 与 SDK 常见报错）
_RATE_LIMIT_PATTERNS = [
    r"rate[\s_-]?limit",
    r"usage[\s_-]?limit",
    r"5-hour",
    r"5 hour",
    r"limit\s+reached",
    r"limit\s+exceeded",
    r"quota\s+exceeded",
    r"too many requests",
    r"resets?\s+at",
    r"please\s+wait",
    r"throttl",
    r"\b429\b",
]


def _is_rate_limit_error(err: Exception | str) -> bool:
    """判断异常是否属于订阅/速率限额。返回 True 则调用方应 sleep 后重试。"""
    text = str(err).lower()
    for pat in _RATE_LIMIT_PATTERNS:
        if re.search(pat, text):
            return True
    return False


# Phase 2 cache schema version——agent prompt 改动后旧 cache 必须失效，否则
# orchestrator 会用旧 prompt 的输出污染新 prompt 的结果。
_CURRENT_CACHE_VERSION = "p2.0"


def _try_load_cache(cache_path: Optional[Path]) -> Optional[dict]:
    """如果 cache 文件存在、合法且版本匹配，返回内部 data；否则 None。

    向后兼容：Phase 1 的 cache 是平铺的 dict（无 _schema_version 字段），
    会被识别为旧版本并返回 None（强制重跑）。这是设计目的。
    """
    if not (cache_path and cache_path.exists()):
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    # 新格式：{_schema_version: "p2.0", data: {...}}
    if raw.get("_schema_version") == _CURRENT_CACHE_VERSION and "data" in raw:
        return raw["data"]
    # 旧格式（Phase 1）或版本不匹配——失效
    return None


def _save_cache(cache_path: Optional[Path], data: dict) -> None:
    """带 schema_version 包装写入。"""
    if cache_path is None:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    wrapped = {
        "_schema_version": _CURRENT_CACHE_VERSION,
        "data": data,
    }
    cache_path.write_text(
        json.dumps(wrapped, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ============================================================
#                      MCP server builders
# ============================================================

def _build_corpus_mcp(corpus: Corpus, persistence, actor: str):
    @tool(
        "list_corpus",
        "列出语料库可用文档。可按 classification（PRO/CON/CRITICAL_OF_BOTH）与 only_analysis 过滤。",
        {"classification": str, "only_analysis": bool},
    )
    async def list_corpus_tool(args: dict[str, Any]) -> dict:
        cls_arg = args.get("classification") or None
        only_analysis = args.get("only_analysis")
        if isinstance(only_analysis, str):
            only_analysis = only_analysis.lower() == "true"
        result = corpus.list_corpus(classification=cls_arg, only_analysis=only_analysis)
        text = json.dumps(result, ensure_ascii=False)
        if persistence:
            persistence.append_event(actor, "tool_use", {
                "tool": "list_corpus", "input": args, "result_count": len(result),
            })
        return {"content": [{"type": "text", "text": text[:8000]}]}

    @tool(
        "read_excerpt",
        "读取指定文件的指定行段（最多 80 行 / 6000 字）。返回原文文本。读取后请把 excerpt 直接拷贝到证据。",
        {"file_id": str, "line_start": int, "line_end": int},
    )
    async def read_excerpt_tool(args: dict[str, Any]) -> dict:
        try:
            file_id = str(args["file_id"])
            line_start = int(args["line_start"])
            line_end = int(args["line_end"])
            text = corpus.read_excerpt(file_id, line_start, line_end, max_lines=80)
            if persistence:
                persistence.append_event(actor, "tool_use", {
                    "tool": "read_excerpt",
                    "input": {"file_id": file_id, "line_start": line_start, "line_end": line_end},
                    "preview": text[:200],
                })
            return {"content": [{"type": "text", "text": text[:6000]}]}
        except Exception as e:
            return {
                "content": [{"type": "text", "text": f"[error] {e!r}"}],
                "isError": True,
            }

    @tool(
        "search_corpus",
        "关键词搜索（≥2 字符），返回每条命中所在文件 + 行号 + 预览。",
        {"query": str, "classification": str, "only_analysis": bool},
    )
    async def search_corpus_tool(args: dict[str, Any]) -> dict:
        cls_arg = args.get("classification") or None
        only_analysis = args.get("only_analysis")
        if isinstance(only_analysis, str):
            only_analysis = only_analysis.lower() == "true"
        result = corpus.search_corpus(
            query=str(args.get("query", "")),
            classification=cls_arg,
            only_analysis=only_analysis,
        )
        text = json.dumps(result, ensure_ascii=False)
        if persistence:
            persistence.append_event(actor, "tool_use", {
                "tool": "search_corpus", "input": args, "hit_count": len(result),
            })
        return {"content": [{"type": "text", "text": text[:12000]}]}

    return create_sdk_mcp_server(
        name="corpus", version="0.1.0",
        tools=[list_corpus_tool, read_excerpt_tool, search_corpus_tool],
    )


def _build_submit_mcp(submit_name: str, capture: SubmitCapture, persistence, actor: str):
    @tool(
        submit_name,
        "提交结构化输出（JSON 字符串 payload）。提交后立即结束本次发言，不要再有任何后续工具调用或文字输出。",
        {"payload": str},
    )
    async def submit_tool_fn(args: dict[str, Any]) -> dict:
        payload = args.get("payload", "")
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            capture.value = data
            capture.error = None
            if persistence:
                persistence.append_event(actor, "submit", {
                    "tool": submit_name, "size_bytes": len(payload) if isinstance(payload, str) else 0,
                })
            return {"content": [{"type": "text", "text": "已收到 payload。请立即结束本次发言。"}]}
        except json.JSONDecodeError as e:
            capture.error = f"JSON parse error: {e}"
            return {
                "content": [{"type": "text", "text": f"JSON 解析失败：{e}。请用合法 JSON 重新提交。"}],
                "isError": True,
            }

    return create_sdk_mcp_server(
        name="submit", version="0.1.0", tools=[submit_tool_fn],
    )


# ============================================================
#                      Run an agent
# ============================================================

async def _run_agent_async(
    actor: str,
    model: str,
    system_prompt: str,
    user_message: str,
    corpus: Corpus,
    persistence,
    ledger: TokenLedger,
    submit_tool_name: str,
    submit_schema_hint: str,
    max_turns: int = 30,
    effort: str = "high",
    cache_path: Optional[Path] = None,
    enable_web: bool = False,
    disable_search: bool = False,
) -> Optional[dict]:
    # 跟踪 SDK 是否真正完成了一次 ResultMessage 流（用于行为模式限额检测）
    result_received = False
    sdk_started = False
    real_work_done = False   # ResultMessage 显示真实工作（cost>0 或 num_turns>1）
    start_time = time.monotonic()
    # Resume 命中：直接返回 cache
    cached = _try_load_cache(cache_path)
    if cached is not None:
        persistence.append_event(actor, "cache_hit", {
            "cache_path": str(cache_path), "claims_or_size": (
                len(cached.get("claims", [])) if "claims" in cached
                else len(cached.get("conflicts", [])) if "conflicts" in cached
                else len(cached.get("scores", [])) if "scores" in cached
                else 0
            ),
        })
        return cached

    capture = SubmitCapture()
    corpus_mcp = _build_corpus_mcp(corpus, persistence, actor)
    submit_mcp = _build_submit_mcp(submit_tool_name, capture, persistence, actor)

    full_system = system_prompt.rstrip() + "\n\n" + submit_schema_hint.strip()

    if disable_search:
        # Synthesizer 模式：只能 read_excerpt 验证已有 evidence，不能新搜索
        allowed = [
            "mcp__corpus__read_excerpt",
            f"mcp__submit__{submit_tool_name}",
        ]
    else:
        allowed = [
            "mcp__corpus__list_corpus",
            "mcp__corpus__search_corpus",
            "mcp__corpus__read_excerpt",
            f"mcp__submit__{submit_tool_name}",
        ]
    if enable_web and not disable_search:
        # Claude Code 内置 WebSearch/WebFetch 直接通过 allowed_tools 启用，
        # 不需要 tools=[preset:claude_code]（与 mcp_servers 冲突）
        allowed.extend(["WebSearch", "WebFetch"])

    options = ClaudeAgentOptions(
        model=model,
        system_prompt=full_system,
        mcp_servers={"corpus": corpus_mcp, "submit": submit_mcp},
        allowed_tools=allowed,
        permission_mode="bypassPermissions",
        max_turns=max_turns,
        effort=effort,
    )

    persistence.append_event(actor, "agent_start", {"model": model, "max_turns": max_turns})

    try:
        async for message in query(prompt=user_message, options=options):
            sdk_started = True
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        text = (block.text or "").strip()
                        if text:
                            persistence.append_event(actor, "text", {"text": text[:600]})
                    elif isinstance(block, ToolUseBlock):
                        # 已经在 tool 函数里 log 过；这里不重复
                        pass
            elif isinstance(message, ResultMessage):
                result_received = True
                usage = message.usage or {}
                if not isinstance(usage, dict):
                    usage = dict(usage) if usage else {}
                cost = float(getattr(message, "total_cost_usd", 0.0) or 0.0)
                num_turns_val = int(getattr(message, "num_turns", 0) or 0)
                # 判断是否是"真实工作"还是"子进程秒崩的占位 result"
                if cost > 0.005 or num_turns_val > 1:
                    real_work_done = True
                ledger.add(actor, usage, cost)
                persistence.append_event(actor, "agent_result", {
                    "subtype": getattr(message, "subtype", None),
                    "num_turns": getattr(message, "num_turns", None),
                    "input": int(usage.get("input_tokens", 0) or 0),
                    "output": int(usage.get("output_tokens", 0) or 0),
                    "cache_read": int(usage.get("cache_read_input_tokens", 0) or 0),
                    "cache_create": int(usage.get("cache_creation_input_tokens", 0) or 0),
                    "cost_usd": round(cost, 4),
                })
            elif isinstance(message, SystemMessage):
                # 元信息，可静默
                pass
    except Exception as e:
        # 多重限额检测策略：
        # 1) 文本关键词匹配（rate limit / 5-hour / 429 等）— 显式信号
        # 2) 行为模式：elapsed < 15s + claude CLI 子进程异常（"exit code 1"）
        #    = 子进程被秒拒（订阅限额最典型特征）
        # 3) 子进程零启动（没收到任何 SDK 消息）— 也是秒拒
        # 4) 启动了但只产生空 ResultMessage（cost=0 且 num_turns≤1）— SDK 占位 result
        # 之所以需要这么多策略：SDK 把 claude CLI 的限额拒绝包装成通用 "Command
        # failed with exit code 1"，stderr 被吞掉，文本完全没有限额关键词。
        elapsed = time.monotonic() - start_time
        keyword_match = _is_rate_limit_error(e)
        looks_like_subprocess_fail = (
            "exit code" in str(e).lower() and "command failed" in str(e).lower()
        )
        quick_fail = elapsed < 15.0 and looks_like_subprocess_fail
        no_real_work = looks_like_subprocess_fail and not real_work_done

        is_rl = keyword_match or quick_fail or no_real_work or (
            looks_like_subprocess_fail and not sdk_started
        )

        if keyword_match:
            reason = "keyword"
        elif quick_fail:
            reason = f"quick_fail({elapsed:.1f}s)"
        elif not sdk_started and looks_like_subprocess_fail:
            reason = "no_sdk_start"
        elif no_real_work:
            reason = "no_real_work"
        else:
            reason = None

        persistence.append_event(actor, "agent_error", {
            "error": repr(e),
            "had_capture": capture.value is not None,
            "sdk_started": sdk_started,
            "result_received": result_received,
            "real_work_done": real_work_done,
            "elapsed_sec": round(elapsed, 1),
            "rate_limit": is_rl,
            "rate_limit_reason": reason,
        })
        # 订阅/速率限额：仅当本轮 agent 未 submit 时才向上抛（让 run_agent 重试）
        # 如果已经 submit 过（capture.value 非空），保留结果不重试，因为 capture 已经
        # 收到完整 payload，max_turns 之后的清理异常对结果无害。
        if is_rl and capture.value is None:
            raise RateLimitError(str(e)) from e
        # max_turns 抛异常但 agent 已 submit 过——fall through，保留 capture
        # （SDK 在 max_turns 触发时会抛 exit_code=1 异常，但 agent 可能已经成功 submit 过）

    if capture.value is None:
        persistence.append_event(actor, "no_submit", {"hint": "agent 未在 max_turns 内调用 submit 工具"})
    else:
        _save_cache(cache_path, capture.value)
        persistence.append_event(actor, "cache_saved", {"path": str(cache_path) if cache_path else None})
    return capture.value


def run_agent(
    actor: str,
    model: str,
    system_prompt: str,
    user_message: str,
    corpus: Corpus,
    persistence,
    ledger: TokenLedger,
    submit_tool_name: str,
    submit_schema_hint: str,
    max_turns: int = 30,
    effort: str = "high",
    cache_path: Optional[Path] = None,
    enable_web: bool = False,
    rate_limit_max_attempts: int = 60,
    rate_limit_sleep_sec: int = 600,
    disable_search: bool = False,
) -> Optional[dict]:
    """同步包装 + 自动重试机制。

    每次调用启动独立的 asyncio event loop。如果触发订阅/速率限额（5-hour
    窗口或日额度），会自动 sleep 后重试，直到达到 max_attempts 上限。

    参数：
      rate_limit_max_attempts  最多尝试次数（含首次调用），默认 60 次
      rate_limit_sleep_sec     每次重试前 sleep 多久，默认 600 秒（10 分钟）

    默认配置 = 60 × 10min = 10 小时容错窗口，足以跨过任何 5 小时 reset。
    """
    last_error: Optional[Exception] = None
    for attempt in range(1, rate_limit_max_attempts + 1):
        try:
            return asyncio.run(_run_agent_async(
                actor, model, system_prompt, user_message,
                corpus, persistence, ledger, submit_tool_name, submit_schema_hint,
                max_turns, effort, cache_path, enable_web, disable_search,
            ))
        except RateLimitError as e:
            last_error = e
            persistence.append_event(actor, "rate_limit_hit", {
                "attempt": attempt,
                "max_attempts": rate_limit_max_attempts,
                "sleep_sec": rate_limit_sleep_sec,
                "error": str(e)[:300],
            })
            if attempt >= rate_limit_max_attempts:
                persistence.append_event(actor, "rate_limit_exhausted", {
                    "total_attempts": attempt,
                    "total_wait_sec": rate_limit_sleep_sec * (attempt - 1),
                })
                print(f"[truth-crucible] {actor}: 已尝试 {attempt} 次仍触发限额，放弃。"
                      f"可日后用 `--resume <run_id>` 续跑。", flush=True)
                raise
            # 控制台可见提示
            mins = rate_limit_sleep_sec // 60
            secs = rate_limit_sleep_sec % 60
            wait_str = f"{mins} 分 {secs} 秒" if secs else f"{mins} 分钟"
            print(f"[truth-crucible] {actor}: 触发订阅限额（尝试 {attempt}/{rate_limit_max_attempts}），"
                  f"等待 {wait_str} 后重试…", flush=True)
            time.sleep(rate_limit_sleep_sec)
            print(f"[truth-crucible] {actor}: 重试中…", flush=True)
    # 不应到达
    if last_error:
        raise last_error
    return None


# ============================================================
#                      Output parsers
# ============================================================

def parse_claims(submitted: Optional[dict], side: Side, round_num: int) -> list[Claim]:
    if not submitted or "claims" not in submitted:
        return []
    out: list[Claim] = []
    for c in submitted["claims"]:
        evs: list[Evidence] = []
        for e in c.get("evidence", []) or []:
            try:
                evs.append(Evidence(
                    file_id=str(e["file_id"]),
                    line_start=int(e["line_start"]),
                    line_end=int(e["line_end"]),
                    excerpt=str(e.get("excerpt", "") or ""),
                    source_class=SourceClass(str(e.get("source_class", "UNKNOWN")).upper()),
                ))
            except (KeyError, ValueError, TypeError):
                continue
        try:
            out.append(Claim(
                id=str(c["id"]),
                side=side,
                round=round_num,
                text=str(c["text"]),
                evidence=evs,
                logic_chain=[str(s) for s in (c.get("logic_chain") or [])],
                vulnerability=str(c.get("vulnerability", "") or ""),
                targets=[str(t) for t in (c.get("targets") or [])],
                confidence=float(c.get("confidence", 0.5) or 0.5),
            ))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def parse_conflicts(submitted: Optional[dict]) -> list[ConflictPoint]:
    if not submitted or "conflicts" not in submitted:
        return []
    out: list[ConflictPoint] = []
    for c in submitted["conflicts"]:
        try:
            out.append(ConflictPoint(
                id=str(c["id"]),
                description=str(c["description"]),
                pro_claim_ids=[str(x) for x in (c.get("pro_claim_ids") or [])],
                con_claim_ids=[str(x) for x in (c.get("con_claim_ids") or [])],
                nature=str(c.get("nature", "") or ""),
            ))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def parse_sycophancy(submitted: Optional[dict]) -> Optional[dict]:
    """解析 Sycophancy Judge 输出。返回 {score: float [0,1], reason, signals}。"""
    if not submitted:
        return None
    try:
        score = float(submitted.get("score", 0.0) or 0.0)
        score = max(0.0, min(1.0, score))  # 夹紧到 [0, 1]
        return {
            "score": score,
            "reason": str(submitted.get("reason", "") or ""),
            "signals": [str(x) for x in (submitted.get("signals") or [])],
        }
    except (KeyError, ValueError, TypeError):
        return None


def parse_steelman(submitted: Optional[dict]) -> Optional[dict]:
    """解析 Steelman agent 输出。返回 dict {steelman_text, strongest_points}。"""
    if not submitted:
        return None
    try:
        text = str(submitted.get("steelman_text", "") or "")
        if len(text) < 50:  # 太短的不算合格
            return None
        return {
            "steelman_text": text,
            "strongest_points": [str(x) for x in (submitted.get("strongest_points") or [])],
        }
    except (KeyError, ValueError, TypeError):
        return None


def parse_evidence_pool(submitted: Optional[dict]) -> list[Evidence]:
    """解析 Researcher 的 evidence_pool 输出。返回 Evidence 列表（未校验）。"""
    if not submitted or "evidence_pool" not in submitted:
        return []
    out: list[Evidence] = []
    for e in submitted["evidence_pool"]:
        try:
            out.append(Evidence(
                file_id=str(e["file_id"]),
                line_start=int(e.get("line_start", 0) or 0),
                line_end=int(e.get("line_end", 0) or 0),
                excerpt=str(e.get("excerpt", "") or ""),
                source_class=SourceClass(str(e.get("source_class", "UNKNOWN")).upper()),
            ))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def parse_meta_audit(submitted: Optional[dict]) -> Optional[dict]:
    """解析 Meta-Judge 的 audit 输出。返回 None 表示提交失败/格式错误。

    返回 dict 含字段：
      audit_pass: bool
      rescore_needed: bool
      rescore_judge_ids: list[str]
      reason: str
      judge_summaries: list[dict]
    """
    if not submitted:
        return None
    try:
        return {
            "audit_pass": bool(submitted.get("audit_pass", False)),
            "rescore_needed": bool(submitted.get("rescore_needed", False)),
            "rescore_judge_ids": [str(x) for x in (submitted.get("rescore_judge_ids") or [])],
            "reason": str(submitted.get("reason", "") or ""),
            "judge_summaries": list(submitted.get("judge_summaries") or []),
        }
    except (KeyError, ValueError, TypeError):
        return None


def parse_scores(submitted: Optional[dict], judge_id: str, weights: dict[str, float]) -> list[ClaimScore]:
    if not submitted or "scores" not in submitted:
        return []
    out: list[ClaimScore] = []
    dims_keys = ("factuality", "validity", "evidence_strength",
                 "responsiveness", "novelty", "robustness")
    for s in submitted["scores"]:
        try:
            dims = {}
            for k in dims_keys:
                v = s.get(k)
                if isinstance(v, dict):
                    dims[k] = DimensionScore(
                        value=float(v.get("value", 0.0) or 0.0),
                        comment=str(v.get("comment", "") or ""),
                    )
                elif isinstance(v, (int, float)):
                    dims[k] = DimensionScore(value=float(v), comment="")
                else:
                    dims[k] = DimensionScore(value=2.5, comment="missing dimension; defaulted")
            weighted = sum(dims[k].value * float(weights.get(k, 0)) for k in dims_keys)
            out.append(ClaimScore(
                claim_id=str(s["claim_id"]),
                judge_id=judge_id,
                factuality=dims["factuality"],
                validity=dims["validity"],
                evidence_strength=dims["evidence_strength"],
                responsiveness=dims["responsiveness"],
                novelty=dims["novelty"],
                robustness=dims["robustness"],
                weighted_total=weighted,
            ))
        except (KeyError, ValueError, TypeError):
            continue
    return out
