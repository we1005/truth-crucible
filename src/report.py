"""Markdown 输出：每轮报告、冲突点矩阵、最终报告。"""
from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from .agents import TokenLedger
from .config import Config
from .models import Claim, ClaimScore, ConflictPoint, FinalScores, Side, VerdictClass


def _claim_block(c: Claim) -> str:
    lines = [
        f"### {c.id}",
        f"**主张：** {c.text}",
    ]
    if c.logic_chain:
        lines.append("**逻辑链：**")
        for step in c.logic_chain:
            lines.append(f"- {step}")
    if c.targets:
        lines.append(f"**回应对象：** {', '.join(c.targets)}")
    if c.vulnerability:
        lines.append(f"**主动声明的弱点：** {c.vulnerability}")
    lines.append(f"**置信度：** {c.confidence:.2f}")
    if c.evidence:
        lines.append(f"**证据（{sum(1 for e in c.evidence if e.verified)}/{len(c.evidence)} 通过校验）：**")
        for ev in c.evidence:
            tag = "✅" if ev.verified else "❌"
            preview = (ev.excerpt or "").strip().replace("\n", " ")[:160]
            lines.append(f"- {tag} `{ev.file_id}:{ev.line_start}-{ev.line_end}` [{ev.source_class.value}]")
            lines.append(f"  > {preview}")
            if not ev.verified and ev.verify_failure_reason:
                lines.append(f"  - *校验失败：{ev.verify_failure_reason}*")
    else:
        lines.append("**证据：** 无（factuality 应严重扣分）")
    return "\n".join(lines)


def compose_round_md(round_num: int, pro_claims: list[Claim],
                     con_claims: list[Claim], conflicts: list[ConflictPoint]) -> str:
    parts: list[str] = [
        f"# DEBATE 第 {round_num} 轮",
        "",
        "## 正方（PRO）本轮论据",
        "",
    ]
    for c in pro_claims:
        parts.append(_claim_block(c))
        parts.append("")
    parts.append("## 反方（CON）本轮论据")
    parts.append("")
    for c in con_claims:
        parts.append(_claim_block(c))
        parts.append("")
    return "\n".join(parts)


def compose_conflicts_md(conflicts: list[ConflictPoint],
                         pro_claims: list[Claim], con_claims: list[Claim],
                         cfg: Config) -> str:
    parts: list[str] = [
        "# 冲突点矩阵（CONFLICT 阶段）",
        "",
        f"**议题**：{cfg.topic_question}",
        "",
        f"裁判从初始 {len(pro_claims)} 条正方论据与 {len(con_claims)} 条反方论据中"
        f"提取出 **{len(conflicts)}** 个核心冲突点：",
        "",
    ]
    for c in conflicts:
        parts.append(f"## {c.id} · {c.nature}")
        parts.append(f"**描述：** {c.description}")
        parts.append(f"**正方涉及论据：** {', '.join(c.pro_claim_ids) or '（无）'}")
        parts.append(f"**反方涉及论据：** {', '.join(c.con_claim_ids) or '（无）'}")
        parts.append("")
    return "\n".join(parts)


def _scores_by_claim(scores: list[ClaimScore]) -> dict[str, list[ClaimScore]]:
    by: dict[str, list[ClaimScore]] = defaultdict(list)
    for s in scores:
        by[s.claim_id].append(s)
    return by


def _verdict_explanation(fs: FinalScores) -> str:
    vc = fs.verdict_class
    if vc == VerdictClass.RESOLVED:
        leaning = fs.leaning.value if fs.leaning else "?"
        return (
            f"**判定：RESOLVED（已决）— 倾向 {leaning}**\n\n"
            f"双方论据加权平均分差距 ≥ 1.5，差距显著超过随机噪声与裁判主观性边界，"
            f"在本议题、本语料库、本评分框架下视为已决。**注意：这是相对裁定，不等于"
            f"绝对真理。**"
        )
    if vc == VerdictClass.CONTESTED_BUT_LEANING:
        leaning = fs.leaning.value if fs.leaning else "?"
        return (
            f"**判定：CONTESTED_BUT_LEANING（争议中倾向 {leaning}）**\n\n"
            f"差距在 0.5–1.5 区间。一方略有优势，但对方的核心论据未被充分反驳，"
            f"且差距在裁判主观性误差范围内。需要更多轮辩论或更强证据才能裁决。"
        )
    return (
        "**判定：UNRESOLVED（未决）**\n\n"
        "双方加权平均分差距 < 0.5，事实层面未分胜负；本议题大概率属于价值框架依赖型，"
        "或现有语料库无法提供决定性证据。"
    )


def compose_final_report(cfg: Config, run_id: str, conflicts: list[ConflictPoint],
                         all_claims: list[Claim], scores: list[ClaimScore],
                         final_scores: FinalScores, ledger: TokenLedger,
                         debate_break_reason: str | None) -> str:
    weights = cfg.scoring["dimensions"]
    fs = final_scores
    by_claim = _scores_by_claim(scores)

    pro_claims = [c for c in all_claims if c.side == Side.PRO]
    con_claims = [c for c in all_claims if c.side == Side.CON]

    # 排序：weighted_total 高的论据排前
    def claim_total(c: Claim) -> float:
        ss = by_claim.get(c.id, [])
        if not ss:
            return -1.0
        return sum(s.weighted_total for s in ss) / len(ss)

    pro_sorted = sorted(pro_claims, key=claim_total, reverse=True)
    con_sorted = sorted(con_claims, key=claim_total, reverse=True)

    parts: list[str] = [
        f"# 真相熔炉 · 最终报告",
        "",
        f"**Run ID**：`{run_id}`",
        f"**议题**：{cfg.topic_question}",
        "",
        "## 一、最终裁定",
        "",
        f"| 维度 | 正方（PRO） | 反方（CON） |",
        f"|------|------------|------------|",
        f"| 加权总分 | {fs.pro.weighted_total:.2f} | {fs.con.weighted_total:.2f} |",
        f"| 加权均分 | {fs.pro.weighted_avg:.2f} | {fs.con.weighted_avg:.2f} |",
        f"| 论据数 | {fs.pro.claim_count} | {fs.con.claim_count} |",
        f"| 通过校验的证据数 | {fs.pro.verified_evidence_count} | {fs.con.verified_evidence_count} |",
        f"| 被丢弃的证据数 | {fs.pro.rejected_evidence_count} | {fs.con.rejected_evidence_count} |",
        "",
        f"**绝对差距（PRO - CON）**：{fs.gap:+.2f}",
        f"**均分差距**：{(fs.pro.weighted_avg - fs.con.weighted_avg):+.2f}",
        "",
        _verdict_explanation(fs),
        "",
        "## 二、评分维度与权重",
        "",
        "| 维度 | 权重 |",
        "|------|------|",
    ]
    for k, v in weights.items():
        parts.append(f"| {k} | {v} |")
    parts.append("")

    parts.extend([
        "## 三、立论各方主张",
        "",
        f"**正方主张**：{cfg.pro_position}",
        "",
        f"**反方主张**：{cfg.con_position}",
        "",
        "## 四、冲突点矩阵",
        "",
    ])
    for c in conflicts:
        parts.append(f"- **{c.id}** ({c.nature})：{c.description}")
    parts.append("")

    parts.append("## 五、正方论据排名（按加权总分降序）")
    parts.append("")
    for c in pro_sorted:
        ss = by_claim.get(c.id, [])
        avg = claim_total(c)
        parts.append(f"### {c.id}（均分 {avg:.2f}）")
        parts.append(f"**主张**：{c.text}")
        if ss:
            parts.append("**分维度（中位数 / max=5）**：")
            for s in ss[:1]:
                parts.append(
                    f"- factuality {s.factuality.value:.1f} · "
                    f"validity {s.validity.value:.1f} · "
                    f"evidence {s.evidence_strength.value:.1f} · "
                    f"responsiveness {s.responsiveness.value:.1f} · "
                    f"novelty {s.novelty.value:.1f} · "
                    f"robustness {s.robustness.value:.1f}"
                )
        parts.append(f"**证据**：{sum(1 for e in c.evidence if e.verified)}/{len(c.evidence)} 通过校验")
        if c.evidence:
            for ev in c.evidence[:2]:
                tag = "✅" if ev.verified else "❌"
                parts.append(f"- {tag} `{ev.file_id}:{ev.line_start}-{ev.line_end}`")
        parts.append("")

    parts.append("## 六、反方论据排名（按加权总分降序）")
    parts.append("")
    for c in con_sorted:
        ss = by_claim.get(c.id, [])
        avg = claim_total(c)
        parts.append(f"### {c.id}（均分 {avg:.2f}）")
        parts.append(f"**主张**：{c.text}")
        if ss:
            parts.append("**分维度**：")
            for s in ss[:1]:
                parts.append(
                    f"- factuality {s.factuality.value:.1f} · "
                    f"validity {s.validity.value:.1f} · "
                    f"evidence {s.evidence_strength.value:.1f} · "
                    f"responsiveness {s.responsiveness.value:.1f} · "
                    f"novelty {s.novelty.value:.1f} · "
                    f"robustness {s.robustness.value:.1f}"
                )
        parts.append(f"**证据**：{sum(1 for e in c.evidence if e.verified)}/{len(c.evidence)} 通过校验")
        if c.evidence:
            for ev in c.evidence[:2]:
                tag = "✅" if ev.verified else "❌"
                parts.append(f"- {tag} `{ev.file_id}:{ev.line_start}-{ev.line_end}`")
        parts.append("")

    # 局限性声明
    parts.extend([
        "## 七、本报告的局限性",
        "",
        "1. **单一裁判**（Phase 1 MVP 限制）：本次只有 1 个 judge 打分，存在位置偏见、"
        "风格偏见与措辞偏见的风险。Phase 2 将引入 3 judge + Meta-Judge。",
        "2. **闭语料**：仅基于本仓库已分类的文档；未启用 Web 检索。如有运动相关重要新事实"
        "未收入语料，本报告无法发现。",
        "3. **同基模型**：所有 agent 使用同一系列模型（Anthropic Claude），共享其训练偏见。"
        "Phase 3 将引入跨模型 cross-check（Gemini / GPT-4）。",
        "4. **评分主观性**：六维评分本质上是 LLM 主观判断的结构化呈现，不是客观真理度量。",
        "5. **议题措辞影响**：议题与立场措辞由人类编写，可能预设了一定倾斜，结果应放在此措辞下"
        "解读。",
        "",
        "## 八、技术统计",
        "",
        f"- 总 token：{ledger.total:,}（input {ledger.input_tokens:,} / output {ledger.output_tokens:,}）",
        f"- 缓存读取：{ledger.cache_read_input_tokens:,}　缓存写入：{ledger.cache_creation_input_tokens:,}",
        f"- DEBATE 退出原因：{debate_break_reason or '完成最大轮数'}",
        "",
        f"- 各 actor 调用统计：",
    ])
    for actor, st in ledger.by_actor.items():
        parts.append(
            f"  - **{actor}**: {st['calls']} 次调用，"
            f"{st['input']:,} in + {st['output']:,} out，"
            f"cache {st['cache_read']:,} read / {st['cache_create']:,} write"
        )
    parts.append("")
    parts.append("---")
    parts.append("*本报告由 Truth Crucible v0.1（Phase 1 MVP）自动生成。*")

    return "\n".join(parts)
