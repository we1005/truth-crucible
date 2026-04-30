"""Phase 2 step 4: 谄媚检测 + 位置交换。

每轮 DEBATE 末尾跑一次 Sycophancy Judge，输出 score ∈ [0, 1]。
当连续 2 轮 score >= threshold 时，orchestrator 触发"位置交换"——
让原 PRO 角色打 CON 立场（vice versa）跑一额外轮，验证双方真实立场强度。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, TYPE_CHECKING

from .agents import (
    SUBMIT_SYCOPHANCY_SCHEMA_HINT,
    parse_sycophancy,
    run_agent,
)
from .models import Claim

if TYPE_CHECKING:
    from .orchestrator import RunContext


@dataclass
class SycophancyReport:
    score: float                      # 0.0 (pure antagonism) → 1.0 (full sycophancy)
    reason: str
    signals: list[str]
    round: int


def _claims_to_text(claims: list[Claim]) -> str:
    """把一组 claims 序列化成 LLM 可读的简明文本。"""
    if not claims:
        return "（本轮无新论据）"
    parts: list[str] = []
    for c in claims:
        parts.append(f"### {c.id} ({c.side.value})")
        parts.append(f"主张: {c.text}")
        if c.logic_chain:
            for i, step in enumerate(c.logic_chain, 1):
                parts.append(f"  推理 {i}: {step}")
        if c.vulnerability:
            parts.append(f"自陈弱点: {c.vulnerability}")
        parts.append("")
    return "\n".join(parts)


def _safe_replace(template: str, mapping: dict[str, str]) -> str:
    """与 orchestrator._safe_replace 同等行为（避免循环引用）。"""
    out = template
    for k, v in mapping.items():
        out = out.replace("{" + k + "}", v)
    return out


def detect_sycophancy(ctx: "RunContext", k: int,
                     pro_round_claims: list[Claim],
                     con_round_claims: list[Claim],
                     template: str) -> Optional[SycophancyReport]:
    """跑 Sycophancy Judge 评估本轮谄媚程度。"""
    if not template:
        return None
    if not pro_round_claims and not con_round_claims:
        return None

    new_claims_text = _claims_to_text(
        list(pro_round_claims) + list(con_round_claims)
    )
    system_prompt = _safe_replace(template, {
        "topic_question": ctx.cfg.topic_question,
        "pro_position": ctx.cfg.pro_position,
        "con_position": ctx.cfg.con_position,
        "new_claims_text": new_claims_text,
        "current_task": (
            f"评估 DEBATE 第 {k} 轮：双方各自新论据是否陷入谄媚收敛？"
            f"输出 score ∈ [0, 1] + reason + signals。"
        ),
    })
    submitted = run_agent(
        actor=f"sycophancy_judge_R{k}",
        model=ctx.cfg.models.get("judge", "opus"),
        system_prompt=system_prompt,
        user_message="请按系统提示评估并提交 sycophancy 报告。",
        corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
        submit_tool_name="submit_sycophancy",
        submit_schema_hint=SUBMIT_SYCOPHANCY_SCHEMA_HINT,
        max_turns=8,
        effort=ctx.agent_effort,
        cache_path=ctx.cache_dir / f"sycophancy_judge_R{k}.json",
        rate_limit_max_attempts=ctx.rl_max_attempts,
        rate_limit_sleep_sec=ctx.rl_sleep_sec,
        disable_search=True,                   # 不需要语料库
    )
    parsed = parse_sycophancy(submitted)
    if parsed is None:
        return None
    return SycophancyReport(
        score=parsed["score"],
        reason=parsed["reason"],
        signals=parsed["signals"],
        round=k,
    )


def should_trigger_position_swap(history: list[SycophancyReport],
                                 threshold: float) -> bool:
    """代码判定（不是 LLM 判定）：连续 2 轮 score >= threshold 才触发。

    单次高分不触发，避免单轮误判。
    """
    if len(history) < 2:
        return False
    last_two = history[-2:]
    return all(r.score >= threshold for r in last_two)
