"""主调度器：状态机 PROPOSE → CONFLICT → DEBATE_LOOP → SCORING → REPORT。

Phase 1 MVP（基于 Claude Agent SDK）：单 Pro Lead + 单 Con Lead + 单 Judge。
"""
from __future__ import annotations

import random
from pathlib import Path
from statistics import median
from typing import Any

from .agents import (
    SUBMIT_CLAIMS_SCHEMA_HINT,
    SUBMIT_CONFLICTS_SCHEMA_HINT,
    SUBMIT_SCORES_SCHEMA_HINT,
    TokenLedger,
    parse_claims, parse_conflicts, parse_scores,
    run_agent,
)
from .config import Config
from .corpus import Corpus
from .models import (
    Claim, ClaimScore, ConflictPoint, FinalScores, Side, SideAggregate, VerdictClass,
)
from .storage import Persistence
from .verify import verify_claims_batch
from .report import compose_round_md, compose_conflicts_md, compose_final_report


PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


def _load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def _safe_replace(template: str, mapping: dict[str, str]) -> str:
    """用 str.replace 而非 .format，避免与 JSON schema 例子里的 {...} 冲突。"""
    out = template
    for k, v in mapping.items():
        out = out.replace("{" + k + "}", v)
    return out


def _format_lead_system(template: str, cfg: Config, current_task: str) -> str:
    return _safe_replace(template, {
        "topic_question": cfg.topic_question,
        "pro_position": cfg.pro_position,
        "con_position": cfg.con_position,
        "topic_context": cfg.topic_context,
        "current_task": current_task,
    })


def _summarize_claims_for_judge(claims: list[Claim]) -> str:
    """裁判看到的简要论据列表（不含原始 excerpt 全文，节省 token）。"""
    lines: list[str] = []
    for c in claims:
        lines.append(f"### {c.id} ({c.side.value}, R{c.round})")
        lines.append(f"- text: {c.text}")
        if c.logic_chain:
            lines.append("- logic_chain:")
            for step in c.logic_chain:
                lines.append(f"  - {step}")
        if c.vulnerability:
            lines.append(f"- vulnerability: {c.vulnerability}")
        if c.targets:
            lines.append(f"- targets: {c.targets}")
        lines.append(f"- evidence_count: {len(c.evidence)} "
                     f"(verified={sum(1 for e in c.evidence if e.verified)})")
        for ev in c.evidence[:3]:
            tag = "✓" if ev.verified else "✗"
            lines.append(f"  {tag} {ev.file_id}:{ev.line_start}-{ev.line_end}  ({ev.source_class.value})")
            preview = (ev.excerpt or "").strip().replace("\n", " ")[:120]
            lines.append(f'     "{preview}"')
        lines.append("")
    return "\n".join(lines)


def _anonymize_claims(claims: list[Claim], seed: int = 42) -> tuple[str, dict[str, Side]]:
    """匿名化：把 PRO/CON 替换为 Side_A/Side_B（随机映射），返回匿名文本与映射表。"""
    rng = random.Random(seed)
    swap = rng.choice([True, False])
    a_side = Side.PRO if not swap else Side.CON
    b_side = Side.CON if not swap else Side.PRO
    side_map = {a_side: "Side_A", b_side: "Side_B"}
    reverse = {"Side_A": a_side, "Side_B": b_side}

    lines: list[str] = []
    for c in claims:
        anon = side_map[c.side]
        lines.append(f"### claim_id={c.id}  side={anon}  round={c.round}")
        lines.append(f"text: {c.text}")
        if c.logic_chain:
            lines.append("logic_chain:")
            for step in c.logic_chain:
                lines.append(f"  - {step}")
        if c.vulnerability:
            lines.append(f"vulnerability: {c.vulnerability}")
        if c.targets:
            lines.append(f"targets: {c.targets}")
        lines.append(f"evidence ({sum(1 for e in c.evidence if e.verified)}/{len(c.evidence)} verified):")
        for ev in c.evidence:
            tag = "✓" if ev.verified else "✗"
            preview = (ev.excerpt or "").strip().replace("\n", " ")[:120]
            lines.append(f'  {tag} {ev.file_id}:{ev.line_start}-{ev.line_end}  [{ev.source_class.value}]  "{preview}"')
        lines.append("")
    return "\n".join(lines), reverse


def _aggregate_scores(scores: list[ClaimScore], claims: list[Claim],
                      weights: dict[str, float]) -> FinalScores:
    """对每条 claim 取多 judge 中位数；按 side 聚合。"""
    by_claim: dict[str, list[ClaimScore]] = {}
    for s in scores:
        by_claim.setdefault(s.claim_id, []).append(s)

    pro_total = 0.0
    con_total = 0.0
    pro_count = 0
    con_count = 0
    pro_verified_ev = 0
    con_verified_ev = 0
    pro_rejected_ev = 0
    con_rejected_ev = 0

    claim_index = {c.id: c for c in claims}

    for claim_id, ss in by_claim.items():
        if claim_id not in claim_index:
            continue
        c = claim_index[claim_id]
        median_total = median(s.weighted_total for s in ss)
        if c.side == Side.PRO:
            pro_total += median_total
            pro_count += 1
            pro_verified_ev += sum(1 for e in c.evidence if e.verified)
        elif c.side == Side.CON:
            con_total += median_total
            con_count += 1
            con_verified_ev += sum(1 for e in c.evidence if e.verified)

    for c in claims:
        rejected_n = sum(1 for e in c.evidence if not e.verified)
        if c.side == Side.PRO:
            pro_rejected_ev += rejected_n
        elif c.side == Side.CON:
            con_rejected_ev += rejected_n

    pro_avg = pro_total / pro_count if pro_count else 0.0
    con_avg = con_total / con_count if con_count else 0.0

    pro_agg = SideAggregate(
        side=Side.PRO, claim_count=pro_count,
        verified_evidence_count=pro_verified_ev,
        rejected_evidence_count=pro_rejected_ev,
        weighted_total=pro_total, weighted_avg=pro_avg,
    )
    con_agg = SideAggregate(
        side=Side.CON, claim_count=con_count,
        verified_evidence_count=con_verified_ev,
        rejected_evidence_count=con_rejected_ev,
        weighted_total=con_total, weighted_avg=con_avg,
    )

    return _classify_verdict(pro_agg, con_agg, weights)


def _classify_verdict(pro: SideAggregate, con: SideAggregate,
                      weights: dict[str, float]) -> FinalScores:
    gap_total = pro.weighted_total - con.weighted_total
    gap_avg = pro.weighted_avg - con.weighted_avg
    abs_gap_avg = abs(gap_avg)

    resolved_min = 1.5
    contested_min = 0.5

    if abs_gap_avg >= resolved_min:
        vc = VerdictClass.RESOLVED
        leaning = Side.PRO if gap_avg > 0 else Side.CON
    elif abs_gap_avg >= contested_min:
        vc = VerdictClass.CONTESTED_BUT_LEANING
        leaning = Side.PRO if gap_avg > 0 else Side.CON
    else:
        vc = VerdictClass.UNRESOLVED
        leaning = None

    return FinalScores(pro=pro, con=con, gap=gap_total, verdict_class=vc, leaning=leaning)


def _apply_thresholds(fs: FinalScores, scoring_cfg: dict) -> FinalScores:
    thresh = scoring_cfg.get("verdict_thresholds", {})
    resolved_min = float(thresh.get("resolved_min_gap", 1.5))
    contested_min = float(thresh.get("contested_min_gap", 0.5))
    gap_avg = fs.pro.weighted_avg - fs.con.weighted_avg
    abs_gap_avg = abs(gap_avg)
    if abs_gap_avg >= resolved_min:
        fs.verdict_class = VerdictClass.RESOLVED
        fs.leaning = Side.PRO if gap_avg > 0 else Side.CON
    elif abs_gap_avg >= contested_min:
        fs.verdict_class = VerdictClass.CONTESTED_BUT_LEANING
        fs.leaning = Side.PRO if gap_avg > 0 else Side.CON
    else:
        fs.verdict_class = VerdictClass.UNRESOLVED
        fs.leaning = None
    return fs


def _convergence_ratio(prev_count: int, curr_count: int) -> float:
    if prev_count <= 0:
        return 1.0
    return curr_count / prev_count


# ============================================================
#                      main pipeline
# ============================================================

def run_truth_crucible(cfg: Config, run_id: str, run_path: Path) -> dict[str, Any]:
    persistence = Persistence(run_path)
    cache_dir = run_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    persistence.append_event("orchestrator", "run_start", {
        "run_id": run_id, "topic": cfg.topic_question,
        "cache_dir": str(cache_dir),
    })

    corpus = Corpus(cfg.corpus_root, cfg.classes, cfg.analysis_suffix)
    persistence.append_event("orchestrator", "corpus_indexed", {
        "file_count": len(corpus.files),
        "by_class": {
            cls: len([f for f in corpus.files.values() if f.classification == cls])
            for cls in cfg.classes
        },
    })

    ledger = TokenLedger()
    pro_template = _load_prompt("pro_lead")
    con_template = _load_prompt("con_lead")
    judge_conf_template = _load_prompt("judge_conflict")
    judge_score_template = _load_prompt("judge_score")
    weights = cfg.scoring["dimensions"]

    max_turns_lead = int(cfg.protocol.get("max_turns_lead", 30))
    max_turns_judge = int(cfg.protocol.get("max_turns_judge", 24))
    agent_effort = str(cfg.protocol.get("agent_effort", "high"))
    enable_web_for_lead = bool(cfg.protocol.get("enable_web_for_lead", False))
    # 订阅限额自动重试配置
    rl_cfg = cfg.protocol.get("rate_limit_retry", {}) or {}
    rl_max_attempts = int(rl_cfg.get("max_attempts", 60))
    rl_sleep_sec = int(rl_cfg.get("sleep_sec", 600))

    # ============ Phase 1: PROPOSE ============
    persistence.append_event("orchestrator", "phase_change", {"to": "PROPOSE"})

    n_initial = int(cfg.protocol["initial_claims_per_side"])

    pro_task = (
        f"这是 PROPOSE 阶段。请提出 {n_initial} 条核心论据，"
        f"id 命名格式 C-PRO-R0-01..0{n_initial}。每条至少 1 条 evidence。"
    )
    pro_submitted = run_agent(
        actor="pro_lead",
        model=cfg.models["pro_lead"],
        system_prompt=_format_lead_system(pro_template, cfg, pro_task),
        user_message="请按系统提示完成 PROPOSE 阶段。",
        corpus=corpus, persistence=persistence, ledger=ledger,
        submit_tool_name="submit_claims",
        submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
        max_turns=max_turns_lead,
        effort=agent_effort,
        cache_path=cache_dir / "pro_lead.json",
        rate_limit_max_attempts=rl_max_attempts,
        rate_limit_sleep_sec=rl_sleep_sec,
        enable_web=enable_web_for_lead,
    )
    pro_claims = parse_claims(pro_submitted, Side.PRO, round_num=0)

    con_task = (
        f"这是 PROPOSE 阶段。请提出 {n_initial} 条核心论据，"
        f"id 命名格式 C-CON-R0-01..0{n_initial}。每条至少 1 条 evidence。"
    )
    con_submitted = run_agent(
        actor="con_lead",
        model=cfg.models["con_lead"],
        system_prompt=_format_lead_system(con_template, cfg, con_task),
        user_message="请按系统提示完成 PROPOSE 阶段。",
        corpus=corpus, persistence=persistence, ledger=ledger,
        submit_tool_name="submit_claims",
        submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
        max_turns=max_turns_lead,
        effort=agent_effort,
        cache_path=cache_dir / "con_lead.json",
        rate_limit_max_attempts=rl_max_attempts,
        rate_limit_sleep_sec=rl_sleep_sec,
        enable_web=enable_web_for_lead,
    )
    con_claims = parse_claims(con_submitted, Side.CON, round_num=0)

    # 校验 evidence
    pro_verify = verify_claims_batch(pro_claims, corpus, drop_unverified=False)
    con_verify = verify_claims_batch(con_claims, corpus, drop_unverified=False)
    persistence.append_event("orchestrator", "verify_propose", {
        "pro": pro_verify, "con": con_verify,
    })
    persistence.save_claims(pro_claims + con_claims)

    # ============ Phase 2: CONFLICT ============
    persistence.append_event("orchestrator", "phase_change", {"to": "CONFLICT"})

    pro_summary = _summarize_claims_for_judge(pro_claims)
    con_summary = _summarize_claims_for_judge(con_claims)
    judge_conflict_system = _safe_replace(judge_conf_template, {
        "topic_question": cfg.topic_question,
        "pro_claims_summary": pro_summary,
        "con_claims_summary": con_summary,
    })
    conflict_submitted = run_agent(
        actor="judge_conflict",
        model=cfg.models["judge"],
        system_prompt=judge_conflict_system,
        user_message="请按系统提示提取冲突点矩阵。",
        corpus=corpus, persistence=persistence, ledger=ledger,
        submit_tool_name="submit_conflicts",
        submit_schema_hint=SUBMIT_CONFLICTS_SCHEMA_HINT,
        max_turns=max_turns_judge,
        effort=agent_effort,
        cache_path=cache_dir / "judge_conflict.json",
        rate_limit_max_attempts=rl_max_attempts,
        rate_limit_sleep_sec=rl_sleep_sec,
    )
    conflicts = parse_conflicts(conflict_submitted)
    persistence.save_conflicts(conflicts)
    persistence.write_md("conflicts.md", compose_conflicts_md(conflicts, pro_claims, con_claims, cfg))

    # ============ Phase 3: DEBATE_LOOP ============
    persistence.append_event("orchestrator", "phase_change", {"to": "DEBATE"})

    max_rounds = int(cfg.protocol["max_rounds"])
    epsilon = float(cfg.protocol.get("convergence_epsilon", 0.2))
    prev_pro_count = max(1, len(pro_claims))
    prev_con_count = max(1, len(con_claims))
    debate_break_reason: str | None = None

    for k in range(1, max_rounds + 1):
        prior_pro = persistence.get_claims_by_side("PRO")
        prior_con = persistence.get_claims_by_side("CON")
        conflicts_brief = "\n".join(
            f"- [{c.id}] ({c.nature}) {c.description}" for c in conflicts
        )

        # ---- Pro 出招 ----
        pro_round_task = (
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）。\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 反方截至目前的论据\n{_summarize_claims_for_judge(prior_con)}\n\n"
            f"请：\n"
            f"1. 优先回应你认为反方最弱或最关键的 1–3 个论据\n"
            f"2. 提出 2–4 条新论据（id 命名 C-PRO-R{k}-NN）\n"
            f"3. 每条 claim 的 targets 字段填上你回应的对方 claim_id\n"
            f"4. 不重复你方在前几轮已提交的论点；推进而非复读"
        )
        pro_submit = run_agent(
            actor=f"pro_lead_R{k}",
            model=cfg.models["pro_lead"],
            system_prompt=_format_lead_system(pro_template, cfg, pro_round_task),
            user_message=f"现在开始第 {k} 轮 DEBATE。",
            corpus=corpus, persistence=persistence, ledger=ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=max_turns_lead,
            effort=agent_effort,
            cache_path=cache_dir / f"pro_lead_R{k}.json",
            rate_limit_max_attempts=rl_max_attempts,
            rate_limit_sleep_sec=rl_sleep_sec,
            enable_web=enable_web_for_lead,
        )
        pro_round_claims = parse_claims(pro_submit, Side.PRO, round_num=k)
        verify_claims_batch(pro_round_claims, corpus, drop_unverified=False)
        persistence.save_claims(pro_round_claims)

        # ---- Con 出招 ----
        prior_pro_after = persistence.get_claims_by_side("PRO")
        con_round_task = (
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）。\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 正方截至目前的论据（含本轮）\n{_summarize_claims_for_judge(prior_pro_after)}\n\n"
            f"请：\n"
            f"1. 优先反驳正方本轮新提出的论据\n"
            f"2. 提出 2–4 条新论据（id 命名 C-CON-R{k}-NN）\n"
            f"3. targets 字段填上你回应的 PRO claim_id\n"
            f"4. 不复读已提交内容"
        )
        con_submit = run_agent(
            actor=f"con_lead_R{k}",
            model=cfg.models["con_lead"],
            system_prompt=_format_lead_system(con_template, cfg, con_round_task),
            user_message=f"现在开始第 {k} 轮 DEBATE。",
            corpus=corpus, persistence=persistence, ledger=ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=max_turns_lead,
            effort=agent_effort,
            cache_path=cache_dir / f"con_lead_R{k}.json",
            rate_limit_max_attempts=rl_max_attempts,
            rate_limit_sleep_sec=rl_sleep_sec,
            enable_web=enable_web_for_lead,
        )
        con_round_claims = parse_claims(con_submit, Side.CON, round_num=k)
        verify_claims_batch(con_round_claims, corpus, drop_unverified=False)
        persistence.save_claims(con_round_claims)

        # 写本轮 markdown
        round_md = compose_round_md(k, pro_round_claims, con_round_claims, conflicts)
        persistence.write_round_md(k, round_md)

        # 收敛检测
        ratio_pro = _convergence_ratio(prev_pro_count, len(pro_round_claims))
        ratio_con = _convergence_ratio(prev_con_count, len(con_round_claims))
        persistence.append_event("orchestrator", "convergence_check", {
            "round": k, "pro_ratio": ratio_pro, "con_ratio": ratio_con,
            "epsilon": epsilon, "tokens_total": ledger.total,
            "cost_usd": round(ledger.total_cost_usd, 4),
        })
        if ratio_pro < epsilon and ratio_con < epsilon:
            debate_break_reason = "convergence"
            break
        prev_pro_count = max(1, len(pro_round_claims))
        prev_con_count = max(1, len(con_round_claims))

        # token 预算熔断
        budget_max = int(cfg.budget.get("max_tokens_per_run", 2_000_000))
        if ledger.total > budget_max * 0.9:
            debate_break_reason = "budget"
            persistence.append_event("orchestrator", "budget_warning", {"tokens": ledger.total})
            break

    # ============ Phase 4: SCORING ============
    persistence.append_event("orchestrator", "phase_change", {"to": "SCORING"})
    all_claims = persistence.get_all_claims()
    anon_text, _reverse = _anonymize_claims(all_claims)
    judge_score_system = _safe_replace(judge_score_template, {
        "topic_question": cfg.topic_question,
        "anonymized_claims": anon_text,
    })
    scores_submit = run_agent(
        actor="judge_score",
        model=cfg.models["judge"],
        system_prompt=judge_score_system,
        user_message="请按系统提示对全部论据打分。",
        corpus=corpus, persistence=persistence, ledger=ledger,
        submit_tool_name="submit_scores",
        submit_schema_hint=SUBMIT_SCORES_SCHEMA_HINT,
        max_turns=max_turns_judge,
        effort=agent_effort,
        cache_path=cache_dir / "judge_score.json",
        rate_limit_max_attempts=rl_max_attempts,
        rate_limit_sleep_sec=rl_sleep_sec,
    )
    scores = parse_scores(scores_submit, judge_id="judge_score", weights=weights)
    persistence.save_scores(scores)

    # ============ Phase 5: REPORT ============
    persistence.append_event("orchestrator", "phase_change", {"to": "REPORT"})
    fs = _aggregate_scores(scores, all_claims, weights)
    fs = _apply_thresholds(fs, cfg.scoring)

    final_md = compose_final_report(
        cfg=cfg, run_id=run_id, conflicts=conflicts,
        all_claims=all_claims, scores=scores, final_scores=fs,
        ledger=ledger, debate_break_reason=debate_break_reason,
    )
    persistence.write_md("final_report.md", final_md)
    persistence.append_event("orchestrator", "run_done", {
        "verdict": fs.verdict_class.value,
        "pro_avg": fs.pro.weighted_avg, "con_avg": fs.con.weighted_avg,
        "tokens_total": ledger.total,
        "cost_usd": round(ledger.total_cost_usd, 4),
    })

    return {
        "run_id": run_id,
        "verdict": fs.verdict_class.value,
        "leaning": fs.leaning.value if fs.leaning else None,
        "pro_avg": fs.pro.weighted_avg,
        "con_avg": fs.con.weighted_avg,
        "tokens": ledger.summary(),
        "claim_count": len(all_claims),
        "score_count": len(scores),
    }
