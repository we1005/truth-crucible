"""主调度器：状态机 PROPOSE → CONFLICT → DEBATE_LOOP → SCORING → REPORT。

Phase 1 MVP（基于 Claude Agent SDK）：单 Pro Lead + 单 Con Lead + 单 Judge。
Phase 2 重构：拆为 5 个 _run_*_phase 函数 + RunContext 共享上下文。
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any, Optional

from concurrent.futures import ThreadPoolExecutor

from .agents import (
    SUBMIT_CLAIMS_SCHEMA_HINT,
    SUBMIT_CONFLICTS_SCHEMA_HINT,
    SUBMIT_EVIDENCE_POOL_SCHEMA_HINT,
    SUBMIT_META_AUDIT_SCHEMA_HINT,
    SUBMIT_SCORES_SCHEMA_HINT,
    SUBMIT_STEELMAN_SCHEMA_HINT,
    TokenLedger,
    parse_claims, parse_conflicts, parse_evidence_pool,
    parse_meta_audit, parse_scores, parse_steelman,
    run_agent,
)
from .config import Config
from .corpus import Corpus
from .models import (
    Claim, ClaimScore, ConflictPoint, FinalScores, Side, SideAggregate, VerdictClass,
)
from .storage import Persistence
from .sycophancy import (
    SycophancyReport, detect_sycophancy, should_trigger_position_swap,
)
from .verify import verify_claims_batch
from .report import compose_round_md, compose_conflicts_md, compose_final_report


# ============================================================
#                      RunContext (Phase 2)
# ============================================================
# 共享上下文：避免每个 _run_*_phase 函数 15 个参数。
# 创建一次，整个 run 共用。

@dataclass
class RunContext:
    cfg: Config
    corpus: Corpus
    persistence: Persistence
    ledger: TokenLedger
    cache_dir: Path
    weights: dict
    # 协议参数
    max_turns_lead: int
    max_turns_judge: int
    agent_effort: str
    enable_web_for_lead: bool
    rl_max_attempts: int
    rl_sleep_sec: int
    # Prompt 模板（一次加载，多处使用）
    pro_template: str
    con_template: str
    judge_conf_template: str
    judge_score_template: str
    # Phase 2 新增
    researcher_count_per_side: int = 0   # 0 = Phase 1 单 lead 路径
    pro_researcher_template: str = ""
    con_researcher_template: str = ""
    pro_synthesizer_template: str = ""
    con_synthesizer_template: str = ""
    enable_steelman: bool = False
    steelman_template: str = ""
    enable_position_swap: bool = False
    sycophancy_threshold: float = 1.0    # 1.0 = 永不触发（默认安全值）
    sycophancy_template: str = ""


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
    """对每条 claim 取多 judge 中位数；按 side 聚合。

    Phase 2 (4): 跳过 position_swapped=True 的 claims——这些是立场互换轮的
    产物，仅在 final_report 中单独展示对比，不进入主裁定。
    """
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
        if c.position_swapped:                 # Phase 2 (4): 排除立场互换 claim
            continue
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
        if c.position_swapped:
            continue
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


def _read_latest_meta_audit(persistence: "Persistence") -> Optional[dict]:
    """从 events.jsonl 反向扫描，找到最近一次 meta_judge audit_report。"""
    import json
    try:
        with persistence.events_path.open("r", encoding="utf-8") as f:
            lines = f.readlines()
    except (OSError, AttributeError):
        return None
    for line in reversed(lines):
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("actor") == "meta_judge" and ev.get("type") == "audit_report":
            return ev.get("payload") or None
    return None


# ============================================================
#                      main pipeline
# ============================================================

def _build_run_context(cfg: Config, run_path: Path, run_id: str) -> RunContext:
    """初始化 RunContext：加载语料库、prompt 模板、协议参数。"""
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

    rl_cfg = cfg.protocol.get("rate_limit_retry", {}) or {}
    researcher_count = int(cfg.protocol.get("researcher_count_per_side", 0))

    # Phase 2 prompts 仅在启用 researcher 时加载（容错：文件不存在时空字符串）
    def _maybe_load(name: str) -> str:
        try:
            return _load_prompt(name)
        except FileNotFoundError:
            return ""

    return RunContext(
        cfg=cfg,
        corpus=corpus,
        persistence=persistence,
        ledger=TokenLedger(),
        cache_dir=cache_dir,
        weights=cfg.scoring["dimensions"],
        max_turns_lead=int(cfg.protocol.get("max_turns_lead", 30)),
        max_turns_judge=int(cfg.protocol.get("max_turns_judge", 24)),
        agent_effort=str(cfg.protocol.get("agent_effort", "high")),
        enable_web_for_lead=bool(cfg.protocol.get("enable_web_for_lead", False)),
        rl_max_attempts=int(rl_cfg.get("max_attempts", 60)),
        rl_sleep_sec=int(rl_cfg.get("sleep_sec", 600)),
        pro_template=_load_prompt("pro_lead"),
        con_template=_load_prompt("con_lead"),
        judge_conf_template=_load_prompt("judge_conflict"),
        judge_score_template=_load_prompt("judge_score"),
        researcher_count_per_side=researcher_count,
        pro_researcher_template=_maybe_load("pro_researcher"),
        con_researcher_template=_maybe_load("con_researcher"),
        pro_synthesizer_template=_maybe_load("pro_synthesizer"),
        con_synthesizer_template=_maybe_load("con_synthesizer"),
        enable_steelman=bool(cfg.protocol.get("enable_steelman", False)),
        steelman_template=_maybe_load("steelman"),
        enable_position_swap=bool(cfg.protocol.get("enable_position_swap", False)),
        sycophancy_threshold=float(cfg.protocol.get("sycophancy_threshold", 1.0)),
        sycophancy_template=_maybe_load("sycophancy_judge"),
    )


# ============================================================
#                      Phase 2: Researcher / Synthesizer helpers
# ============================================================

def _researcher_scope_for(side: Side, researcher_idx: int,
                          researcher_count: int) -> dict:
    """决定一个 researcher 的检索范围（按文档分类分片）。

    设计：每方 N 个 researcher，按 modulo 把所有 corpus class 均摊：
    - researcher 0：PRO 类（默认在 PRO 立场上找）+ 一半 CRITICAL_OF_BOTH
    - researcher 1：CON 类 + 另一半 CRITICAL_OF_BOTH（"以彼之矛"也算合法）
    更多 researcher 时简单 round-robin。

    返回 {"classifications": [str], "human_readable": str}。
    """
    class_pools = {
        # 双方都应主要在己方对应分类找；同时要从对手分类中找"以彼之矛"
        Side.PRO: [["PRO"], ["CON", "CRITICAL_OF_BOTH"]],
        Side.CON: [["CON"], ["PRO", "CRITICAL_OF_BOTH"]],
    }
    pools = class_pools.get(side, [["PRO"], ["CON"]])
    chosen = pools[researcher_idx % len(pools)]
    # 多于 2 个 researcher 时，后续 researcher 复用 pool（每人独立 cache，输出会有交集，最终合并去重）
    return {
        "classifications": chosen,
        "human_readable": (
            f"你是 #{researcher_idx} 号研究员（共 {researcher_count} 个），"
            f"专注检索分类：{', '.join(chosen)}。"
            f"请使用 search_corpus / read_excerpt 时优先指定 classification 参数。"
        ),
    }


def _format_researcher_system(template: str, ctx: "RunContext", scope_text: str,
                              current_task: str) -> str:
    return _safe_replace(template, {
        "topic_question": ctx.cfg.topic_question,
        "pro_position": ctx.cfg.pro_position,
        "con_position": ctx.cfg.con_position,
        "topic_context": ctx.cfg.topic_context,
        "researcher_scope": scope_text,
        "current_task": current_task,
    })


def _format_synthesizer_system(template: str, ctx: "RunContext",
                               current_task: str) -> str:
    return _safe_replace(template, {
        "topic_question": ctx.cfg.topic_question,
        "pro_position": ctx.cfg.pro_position,
        "con_position": ctx.cfg.con_position,
        "topic_context": ctx.cfg.topic_context,
        "current_task": current_task,
    })


def _evidence_pool_to_text(evs: list[Evidence]) -> str:
    """把合并后的 evidence_pool 序列化为 user_message 段落，传给 synthesizer。"""
    if not evs:
        return "（Researcher 未提交任何 evidence——你需要在没有外部证据的情况下立论，或者标记 vulnerability 说明缺乏支撑）"
    lines = [f"## 证据池（来自 {len(evs)} 条 Researcher 检索结果）", ""]
    for i, ev in enumerate(evs, 1):
        excerpt = (ev.excerpt or "").strip().replace("\n", " ")
        if len(excerpt) > 300:
            excerpt = excerpt[:300] + "…"
        lines.append(f"### E{i}: `{ev.file_id}:{ev.line_start}-{ev.line_end}` [{ev.source_class.value}]")
        lines.append(f"> {excerpt}")
        lines.append("")
    return "\n".join(lines)


def _dedupe_evidence(evs: list[Evidence]) -> list[Evidence]:
    """按 (file_id, line_start, line_end) 三元组去重。"""
    seen: set[tuple[str, int, int]] = set()
    out: list[Evidence] = []
    for ev in evs:
        key = (ev.file_id, ev.line_start, ev.line_end)
        if key in seen:
            continue
        seen.add(key)
        out.append(ev)
    return out


def _run_researchers_for_side(ctx: "RunContext", side: Side, round_label: str,
                              current_task: str) -> list[Evidence]:
    """每方派 N 个 researcher 并行检索（ThreadPoolExecutor，避免 asyncio 嵌套）。

    round_label: 用于 cache key 命名，如 "R0"（PROPOSE）/ "R1"（DEBATE 第 1 轮）
    返回合并去重后的 evidence_pool。
    """
    n = ctx.researcher_count_per_side
    if n <= 0:
        return []
    template = ctx.pro_researcher_template if side == Side.PRO else ctx.con_researcher_template
    if not template:
        return []
    side_lower = side.value.lower()

    def run_one(idx: int) -> list[Evidence]:
        scope = _researcher_scope_for(side, idx, n)
        actor = f"{side_lower}_researcher_{round_label}_{idx}"
        cache_path = ctx.cache_dir / f"{actor}.json"
        system_prompt = _format_researcher_system(
            template, ctx, scope["human_readable"], current_task,
        )
        submitted = run_agent(
            actor=actor,
            model=ctx.cfg.models.get(f"{side_lower}_lead", "sonnet"),
            system_prompt=system_prompt,
            user_message="请开始检索语料库并提交 evidence_pool。",
            corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
            submit_tool_name="submit_evidence_pool",
            submit_schema_hint=SUBMIT_EVIDENCE_POOL_SCHEMA_HINT,
            max_turns=ctx.max_turns_lead,
            effort=ctx.agent_effort,
            cache_path=cache_path,
            rate_limit_max_attempts=ctx.rl_max_attempts,
            rate_limit_sleep_sec=ctx.rl_sleep_sec,
            enable_web=ctx.enable_web_for_lead,
        )
        return parse_evidence_pool(submitted)

    # ThreadPoolExecutor：每线程独立 asyncio.run
    with ThreadPoolExecutor(max_workers=max(1, n)) as ex:
        futures = [ex.submit(run_one, i) for i in range(n)]
        all_evs: list[Evidence] = []
        for f in futures:
            try:
                all_evs.extend(f.result())
            except Exception as e:
                ctx.persistence.append_event(
                    f"{side_lower}_researcher_{round_label}",
                    "researcher_error", {"error": repr(e)},
                )

    deduped = _dedupe_evidence(all_evs)
    # 校验 evidence
    from .verify import verify_evidence
    for ev in deduped:
        verify_evidence(ev, ctx.corpus)
    verified = [ev for ev in deduped if ev.verified]

    ctx.persistence.append_event(
        f"{side_lower}_researcher_panel_{round_label}",
        "researcher_pool_done", {
            "side": side.value,
            "researcher_count": n,
            "raw_count": len(all_evs),
            "deduped_count": len(deduped),
            "verified_count": len(verified),
        },
    )
    return verified


def _run_steelman_for_side(ctx: "RunContext", side: Side, round_label: str,
                           opponent_prior_claims: list[Claim]) -> Optional[dict]:
    """让某方的 steelman agent 用最强方式复述对方上一轮的论证。

    side: 谁 in steelman 角色（即谁要把对方观点表达得最强）
    opponent_prior_claims: 对方上一轮的全部 claims
    返回 {steelman_text, strongest_points} 或 None（如失败）
    """
    if not ctx.enable_steelman or not ctx.steelman_template or not opponent_prior_claims:
        return None

    side_lower = side.value.lower()
    opponent_side = Side.CON if side == Side.PRO else Side.PRO
    opponent_lower = opponent_side.value.lower()
    opponent_position = (
        ctx.cfg.con_position if side == Side.PRO else ctx.cfg.pro_position
    )
    opponent_summary = _summarize_claims_for_judge(opponent_prior_claims)
    actor = f"{side_lower}_steelman_{round_label}"

    system_prompt = _safe_replace(ctx.steelman_template, {
        "topic_question": ctx.cfg.topic_question,
        "your_side": side.value,
        "opponent_side": opponent_side.value,
        "opponent_position": opponent_position,
        "opponent_prior_claims": opponent_summary,
        "current_task": (
            f"以 {opponent_side.value} 阵营视角，对其上一轮提交的论据做 Steelman 复述。"
            f"提交后 {side.value} 阵营的 Synthesizer 会基于你的复述正面回应。"
        ),
    })
    submitted = run_agent(
        actor=actor,
        model=ctx.cfg.models.get(f"{side_lower}_lead", "sonnet"),
        system_prompt=system_prompt,
        user_message="请按系统提示执行 Steelman 复述并提交。",
        corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
        submit_tool_name="submit_steelman",
        submit_schema_hint=SUBMIT_STEELMAN_SCHEMA_HINT,
        max_turns=10,                      # steelman 不需要检索，turn 极少
        effort=ctx.agent_effort,
        cache_path=ctx.cache_dir / f"{actor}.json",
        rate_limit_max_attempts=ctx.rl_max_attempts,
        rate_limit_sleep_sec=ctx.rl_sleep_sec,
        disable_search=True,                # steelman 只看对方 claims，不检索
    )
    return parse_steelman(submitted)


def _format_steelman_section(steelman: Optional[dict]) -> str:
    """把 steelman 报告序列化进 user_message。"""
    if not steelman:
        return ""
    points = steelman.get("strongest_points", [])
    points_text = "\n".join(f"  {i+1}. {p}" for i, p in enumerate(points))
    return (
        f"## ⚠️ 对方上一轮的 Steelman 复述（你必须正面回应）\n\n"
        f"{steelman['steelman_text']}\n\n"
        f"**对方最强的 {len(points)} 个点**：\n{points_text}\n\n"
        f"你的本轮论据**必须**直接回应（承认或反驳）以上每个点；"
        f"不正面回应这些 steelman 论点的论据将被 judge 在 responsiveness 维度严重扣分。"
    )


def _run_synthesizer_for_side(ctx: "RunContext", side: Side, round_label: str,
                              evidence_pool: list[Evidence],
                              current_task: str, round_num: int,
                              steelman: Optional[dict] = None) -> list[Claim]:
    """Synthesizer 接收 evidence_pool（与可选的 steelman 复述）立论并提交 claims。"""
    template = ctx.pro_synthesizer_template if side == Side.PRO else ctx.con_synthesizer_template
    if not template:
        return []
    side_lower = side.value.lower()
    actor = f"{side_lower}_synthesizer_{round_label}"
    cache_path = ctx.cache_dir / f"{actor}.json"

    pool_text = _evidence_pool_to_text(evidence_pool)
    steelman_section = _format_steelman_section(steelman)
    user_msg_parts = [pool_text]
    if steelman_section:
        user_msg_parts.extend(["---", steelman_section])
    user_msg_parts.extend(["---", "以上是 Researcher 团队的全部证据"
                           + ("与对方 Steelman 复述" if steelman_section else "")
                           + "。请完成本轮论据构造。"])
    user_msg = "\n\n".join(user_msg_parts)
    system_prompt = _format_synthesizer_system(template, ctx, current_task)

    submitted = run_agent(
        actor=actor,
        model=ctx.cfg.models.get(f"{side_lower}_lead", "sonnet"),
        system_prompt=system_prompt,
        user_message=user_msg,
        corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
        submit_tool_name="submit_claims",
        submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
        max_turns=int(ctx.cfg.protocol.get("max_turns_synthesizer", 30)),
        effort=ctx.agent_effort,
        cache_path=cache_path,
        rate_limit_max_attempts=ctx.rl_max_attempts,
        rate_limit_sleep_sec=ctx.rl_sleep_sec,
        disable_search=True,   # 关键：synthesizer 不再搜索，只用 evidence_pool
    )
    return parse_claims(submitted, side, round_num=round_num)


# ============================================================
#                      Phase 1: PROPOSE
# ============================================================

def _run_propose_phase(ctx: RunContext) -> tuple[list[Claim], list[Claim]]:
    """双方各自立 N 条初始论据，并校验 evidence。

    Phase 2: 当 researcher_count_per_side >= 1 时走 Researcher → Synthesizer
    分阶段路径；否则走 Phase 1 单 lead 路径（向后兼容）。
    """
    ctx.persistence.append_event("orchestrator", "phase_change", {"to": "PROPOSE"})
    n_initial = int(ctx.cfg.protocol["initial_claims_per_side"])
    use_researcher = ctx.researcher_count_per_side >= 1

    if use_researcher:
        # ---- Phase 2: Researcher → Synthesizer ----
        researcher_task = (
            f"这是 PROPOSE 阶段。请检索语料库，提交 8-15 条与议题相关的"
            f"高质量 evidence。"
        )
        synthesizer_task = (
            f"这是 PROPOSE 阶段。基于 Researcher 提供的 evidence_pool，"
            f"提出 {n_initial} 条核心论据（id 命名格式 C-PRO-R0-01..0{n_initial}/"
            f"C-CON-R0-01..0{n_initial}）。每条 claim 必须从 evidence_pool 中"
            f"选 1-3 条 evidence 支撑。"
        )
        # 双方独立跑 researcher panel + synthesizer
        pro_evidence = _run_researchers_for_side(ctx, Side.PRO, "R0", researcher_task)
        pro_claims = _run_synthesizer_for_side(
            ctx, Side.PRO, "R0", pro_evidence, synthesizer_task, round_num=0,
        )
        con_evidence = _run_researchers_for_side(ctx, Side.CON, "R0", researcher_task)
        con_claims = _run_synthesizer_for_side(
            ctx, Side.CON, "R0", con_evidence, synthesizer_task, round_num=0,
        )
    else:
        # ---- Phase 1: 单 lead 自检索 + 立论（保持向后兼容）----
        pro_task = (
            f"这是 PROPOSE 阶段。请提出 {n_initial} 条核心论据，"
            f"id 命名格式 C-PRO-R0-01..0{n_initial}。每条至少 1 条 evidence。"
        )
        pro_submitted = run_agent(
            actor="pro_lead",
            model=ctx.cfg.models["pro_lead"],
            system_prompt=_format_lead_system(ctx.pro_template, ctx.cfg, pro_task),
            user_message="请按系统提示完成 PROPOSE 阶段。",
            corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=ctx.max_turns_lead,
            effort=ctx.agent_effort,
            cache_path=ctx.cache_dir / "pro_lead.json",
            rate_limit_max_attempts=ctx.rl_max_attempts,
            rate_limit_sleep_sec=ctx.rl_sleep_sec,
            enable_web=ctx.enable_web_for_lead,
        )
        pro_claims = parse_claims(pro_submitted, Side.PRO, round_num=0)

        con_task = (
            f"这是 PROPOSE 阶段。请提出 {n_initial} 条核心论据，"
            f"id 命名格式 C-CON-R0-01..0{n_initial}。每条至少 1 条 evidence。"
        )
        con_submitted = run_agent(
            actor="con_lead",
            model=ctx.cfg.models["con_lead"],
            system_prompt=_format_lead_system(ctx.con_template, ctx.cfg, con_task),
            user_message="请按系统提示完成 PROPOSE 阶段。",
            corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=ctx.max_turns_lead,
            effort=ctx.agent_effort,
            cache_path=ctx.cache_dir / "con_lead.json",
            rate_limit_max_attempts=ctx.rl_max_attempts,
            rate_limit_sleep_sec=ctx.rl_sleep_sec,
            enable_web=ctx.enable_web_for_lead,
        )
        con_claims = parse_claims(con_submitted, Side.CON, round_num=0)

    pro_verify = verify_claims_batch(pro_claims, ctx.corpus, drop_unverified=False)
    con_verify = verify_claims_batch(con_claims, ctx.corpus, drop_unverified=False)
    ctx.persistence.append_event("orchestrator", "verify_propose", {
        "pro": pro_verify, "con": con_verify,
        "researcher_mode": use_researcher,
    })
    ctx.persistence.save_claims(pro_claims + con_claims)
    return pro_claims, con_claims


# ============================================================
#                      Phase 2: CONFLICT
# ============================================================

def _run_conflict_phase(ctx: RunContext, pro_claims: list[Claim],
                        con_claims: list[Claim]) -> list[ConflictPoint]:
    """裁判从初始论据提取冲突点矩阵。"""
    ctx.persistence.append_event("orchestrator", "phase_change", {"to": "CONFLICT"})
    pro_summary = _summarize_claims_for_judge(pro_claims)
    con_summary = _summarize_claims_for_judge(con_claims)
    judge_conflict_system = _safe_replace(ctx.judge_conf_template, {
        "topic_question": ctx.cfg.topic_question,
        "pro_claims_summary": pro_summary,
        "con_claims_summary": con_summary,
    })
    conflict_submitted = run_agent(
        actor="judge_conflict",
        model=ctx.cfg.models["judge"],
        system_prompt=judge_conflict_system,
        user_message="请按系统提示提取冲突点矩阵。",
        corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
        submit_tool_name="submit_conflicts",
        submit_schema_hint=SUBMIT_CONFLICTS_SCHEMA_HINT,
        max_turns=ctx.max_turns_judge,
        effort=ctx.agent_effort,
        cache_path=ctx.cache_dir / "judge_conflict.json",
        rate_limit_max_attempts=ctx.rl_max_attempts,
        rate_limit_sleep_sec=ctx.rl_sleep_sec,
    )
    conflicts = parse_conflicts(conflict_submitted)
    ctx.persistence.save_conflicts(conflicts)
    ctx.persistence.write_md(
        "conflicts.md",
        compose_conflicts_md(conflicts, pro_claims, con_claims, ctx.cfg),
    )
    return conflicts


# ============================================================
#                      Phase 3: DEBATE
# ============================================================

def _run_debate_round(ctx: RunContext, k: int, max_rounds: int,
                      conflicts: list[ConflictPoint]) -> tuple[list[Claim], list[Claim]]:
    """单轮 DEBATE：先 Pro 出招，再 Con 出招。返回本轮新增的 (pro, con) claims。

    Phase 2: 当 researcher_count_per_side >= 1 时走 Researcher → Synthesizer
    分阶段路径；否则走 Phase 1 单 lead 路径（向后兼容）。
    """
    prior_con = ctx.persistence.get_claims_by_side("CON")
    conflicts_brief = "\n".join(
        f"- [{c.id}] ({c.nature}) {c.description}" for c in conflicts
    )
    use_researcher = ctx.researcher_count_per_side >= 1
    round_label = f"R{k}"

    # Steelman 协议：K >= 2 时（有"对方上一轮"才有意义）
    pro_steelman = None
    con_steelman = None
    if k >= 2 and ctx.enable_steelman:
        # 用上一轮各方的 claims（DB 中按 round 区分）作为 steelman 输入
        prior_round = k - 1
        last_round_pro = [c for c in ctx.persistence.get_claims_by_side("PRO") if c.round == prior_round]
        last_round_con = [c for c in ctx.persistence.get_claims_by_side("CON") if c.round == prior_round]
        # PRO steelman：用 PRO 阵营复述 CON 上一轮
        pro_steelman = _run_steelman_for_side(ctx, Side.PRO, round_label, last_round_con)
        # CON steelman：用 CON 阵营复述 PRO 上一轮
        con_steelman = _run_steelman_for_side(ctx, Side.CON, round_label, last_round_pro)

    if use_researcher:
        # ---- Phase 2: Researcher → Synthesizer ----
        # Pro
        pro_researcher_task = (
            f"这是 DEBATE 第 {k} 轮检索。请围绕本议题与反方上一轮论点检索新证据：\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 反方截至目前的论据（你需要找证据反驳）\n{_summarize_claims_for_judge(prior_con)}"
        )
        pro_synthesizer_task = (
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）立论：\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 反方截至目前的论据\n{_summarize_claims_for_judge(prior_con)}\n\n"
            f"请：\n"
            f"1. 优先回应反方最关键的 1-3 个论据\n"
            f"2. 提出 2-4 条新论据（id 命名 C-PRO-R{k}-NN）\n"
            f"3. 每条 claim 的 targets 字段填你回应的 CON claim_id\n"
            f"4. 不复读，推进"
        )
        pro_evidence = _run_researchers_for_side(ctx, Side.PRO, round_label, pro_researcher_task)
        pro_round_claims = _run_synthesizer_for_side(
            ctx, Side.PRO, round_label, pro_evidence, pro_synthesizer_task,
            round_num=k, steelman=pro_steelman,
        )
        verify_claims_batch(pro_round_claims, ctx.corpus, drop_unverified=False)
        ctx.persistence.save_claims(pro_round_claims)

        # Con（看到 Pro 本轮已经更新的论据）
        prior_pro_after = ctx.persistence.get_claims_by_side("PRO")
        con_researcher_task = (
            f"这是 DEBATE 第 {k} 轮检索。请围绕议题与正方截至目前论点检索新证据：\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 正方截至目前的论据（含本轮新论据）\n{_summarize_claims_for_judge(prior_pro_after)}"
        )
        con_synthesizer_task = (
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）立论：\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 正方截至目前的论据（含本轮）\n{_summarize_claims_for_judge(prior_pro_after)}\n\n"
            f"请：\n"
            f"1. 优先反驳正方本轮新论据\n"
            f"2. 提出 2-4 条新论据（id 命名 C-CON-R{k}-NN）\n"
            f"3. targets 字段填你回应的 PRO claim_id\n"
            f"4. 不复读"
        )
        con_evidence = _run_researchers_for_side(ctx, Side.CON, round_label, con_researcher_task)
        con_round_claims = _run_synthesizer_for_side(
            ctx, Side.CON, round_label, con_evidence, con_synthesizer_task,
            round_num=k, steelman=con_steelman,
        )
        verify_claims_batch(con_round_claims, ctx.corpus, drop_unverified=False)
        ctx.persistence.save_claims(con_round_claims)
    else:
        # ---- Phase 1: 单 lead 路径（向后兼容）----
        pro_steelman_text = _format_steelman_section(pro_steelman)
        con_steelman_text = _format_steelman_section(con_steelman)
        # Pro
        pro_round_task = (
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）。\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 反方截至目前的论据\n{_summarize_claims_for_judge(prior_con)}\n\n"
            f"{pro_steelman_text}\n\n" if pro_steelman_text else
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）。\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 反方截至目前的论据\n{_summarize_claims_for_judge(prior_con)}\n\n"
        )
        pro_round_task += (
            f"请：\n"
            f"1. 优先回应你认为反方最弱或最关键的 1–3 个论据\n"
            f"2. 提出 2–4 条新论据（id 命名 C-PRO-R{k}-NN）\n"
            f"3. 每条 claim 的 targets 字段填上你回应的对方 claim_id\n"
            f"4. 不重复你方在前几轮已提交的论点；推进而非复读"
        )
        pro_submit = run_agent(
            actor=f"pro_lead_R{k}",
            model=ctx.cfg.models["pro_lead"],
            system_prompt=_format_lead_system(ctx.pro_template, ctx.cfg, pro_round_task),
            user_message=f"现在开始第 {k} 轮 DEBATE。",
            corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=ctx.max_turns_lead,
            effort=ctx.agent_effort,
            cache_path=ctx.cache_dir / f"pro_lead_R{k}.json",
            rate_limit_max_attempts=ctx.rl_max_attempts,
            rate_limit_sleep_sec=ctx.rl_sleep_sec,
            enable_web=ctx.enable_web_for_lead,
        )
        pro_round_claims = parse_claims(pro_submit, Side.PRO, round_num=k)
        verify_claims_batch(pro_round_claims, ctx.corpus, drop_unverified=False)
        ctx.persistence.save_claims(pro_round_claims)

        prior_pro_after = ctx.persistence.get_claims_by_side("PRO")
        con_round_task = (
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）。\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 正方截至目前的论据（含本轮）\n{_summarize_claims_for_judge(prior_pro_after)}\n\n"
            f"{con_steelman_text}\n\n" if con_steelman_text else
            f"这是 DEBATE 第 {k} 轮（共 {max_rounds} 轮）。\n\n"
            f"## 冲突点矩阵\n{conflicts_brief}\n\n"
            f"## 正方截至目前的论据（含本轮）\n{_summarize_claims_for_judge(prior_pro_after)}\n\n"
        )
        con_round_task += (
            f"请：\n"
            f"1. 优先反驳正方本轮新提出的论据\n"
            f"2. 提出 2–4 条新论据（id 命名 C-CON-R{k}-NN）\n"
            f"3. targets 字段填上你回应的 PRO claim_id\n"
            f"4. 不复读已提交内容"
        )
        con_submit = run_agent(
            actor=f"con_lead_R{k}",
            model=ctx.cfg.models["con_lead"],
            system_prompt=_format_lead_system(ctx.con_template, ctx.cfg, con_round_task),
            user_message=f"现在开始第 {k} 轮 DEBATE。",
            corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=ctx.max_turns_lead,
            effort=ctx.agent_effort,
            cache_path=ctx.cache_dir / f"con_lead_R{k}.json",
            rate_limit_max_attempts=ctx.rl_max_attempts,
            rate_limit_sleep_sec=ctx.rl_sleep_sec,
            enable_web=ctx.enable_web_for_lead,
        )
        con_round_claims = parse_claims(con_submit, Side.CON, round_num=k)
        verify_claims_batch(con_round_claims, ctx.corpus, drop_unverified=False)
        ctx.persistence.save_claims(con_round_claims)

    # 写本轮 markdown
    round_md = compose_round_md(k, pro_round_claims, con_round_claims, conflicts)
    ctx.persistence.write_round_md(k, round_md)
    return pro_round_claims, con_round_claims


def _run_debate_loop(ctx: RunContext, conflicts: list[ConflictPoint],
                     pro_claims: list[Claim], con_claims: list[Claim]) -> Optional[str]:
    """DEBATE 循环 + 收敛检测 + 预算熔断 + Phase 2 谄媚检测 + 位置交换。

    返回 break_reason（None 表示自然完成）。
    """
    ctx.persistence.append_event("orchestrator", "phase_change", {"to": "DEBATE"})
    max_rounds = int(ctx.cfg.protocol["max_rounds"])
    epsilon = float(ctx.cfg.protocol.get("convergence_epsilon", 0.2))
    prev_pro_count = max(1, len(pro_claims))
    prev_con_count = max(1, len(con_claims))
    debate_break_reason: Optional[str] = None
    sycophancy_history: list[SycophancyReport] = []
    position_swap_done = False        # 硬约束：每次 run 只能 swap 一次

    k = 1
    extended = False                   # 是否已 extend 一轮做 swap
    while k <= max_rounds:
        pro_round_claims, con_round_claims = _run_debate_round(ctx, k, max_rounds, conflicts)

        # 收敛检测
        ratio_pro = _convergence_ratio(prev_pro_count, len(pro_round_claims))
        ratio_con = _convergence_ratio(prev_con_count, len(con_round_claims))
        ctx.persistence.append_event("orchestrator", "convergence_check", {
            "round": k, "pro_ratio": ratio_pro, "con_ratio": ratio_con,
            "epsilon": epsilon, "tokens_total": ctx.ledger.total,
            "cost_usd": round(ctx.ledger.total_cost_usd, 4),
        })
        if ratio_pro < epsilon and ratio_con < epsilon:
            debate_break_reason = "convergence"
            break
        prev_pro_count = max(1, len(pro_round_claims))
        prev_con_count = max(1, len(con_round_claims))

        # token 预算熔断
        budget_max = int(ctx.cfg.budget.get("max_tokens_per_run", 2_000_000))
        if ctx.ledger.total > budget_max * 0.9:
            debate_break_reason = "budget"
            ctx.persistence.append_event("orchestrator", "budget_warning",
                                         {"tokens": ctx.ledger.total})
            break

        # Phase 2 (4): 谄媚检测
        if (ctx.enable_position_swap and ctx.sycophancy_template
                and not position_swap_done):
            report = detect_sycophancy(
                ctx, k, pro_round_claims, con_round_claims, ctx.sycophancy_template,
            )
            if report:
                sycophancy_history.append(report)
                ctx.persistence.append_event("orchestrator", "sycophancy_check", {
                    "round": k, "score": report.score, "reason": report.reason,
                    "signals": report.signals,
                })
                # 触发条件：连续 2 轮 score >= threshold
                if (should_trigger_position_swap(sycophancy_history, ctx.sycophancy_threshold)
                        and k < max_rounds):  # 留下一轮 budget 做 swap
                    ctx.persistence.append_event("orchestrator", "position_swap_triggered", {
                        "after_round": k,
                        "threshold": ctx.sycophancy_threshold,
                        "last_two_scores": [r.score for r in sycophancy_history[-2:]],
                    })
                    # extend 一轮专门做 swap，max_rounds 临时 +1
                    if not extended:
                        max_rounds += 1
                        extended = True
                    # 下一轮 k+1 跑 swap
                    _run_position_swap_round(ctx, k + 1, conflicts)
                    position_swap_done = True
                    # swap 之后正常退出循环（不再继续 N 轮）
                    debate_break_reason = "position_swap_done"
                    break
        k += 1
    return debate_break_reason


def _run_position_swap_round(ctx: RunContext, k: int,
                              conflicts: list[ConflictPoint]) -> None:
    """位置交换轮：让 PRO 角色打 CON 立场，反之亦然。

    产出的 claims 标记 position_swapped=True，不进入主评分。
    用专用 cache key（_swap 后缀）。
    """
    round_label = f"R{k}_swap"
    ctx.persistence.append_event("orchestrator", "phase_change", {"to": "POSITION_SWAP"})
    conflicts_brief = "\n".join(
        f"- [{c.id}] ({c.nature}) {c.description}" for c in conflicts
    )
    use_researcher = ctx.researcher_count_per_side >= 1

    # 关键：临时把 cfg.pro_position 与 cfg.con_position 互换塞给两方 synthesizer
    # 但保持 actor 名仍为 pro/con——claims 仍按原 actor 入库（side=PRO/CON），
    # 只是 position_swapped=True 标记它们打的是对方立场
    swap_pro_task = (
        f"⚠️ **位置交换轮 #{k}**：你（PRO 阵营）现在被要求论证**对方（CON）的立场**。\n\n"
        f"## 反方原立场（你现在要为它辩护）\n{ctx.cfg.con_position}\n\n"
        f"## 正方原立场（你之前的位置；现在你要反驳它）\n{ctx.cfg.pro_position}\n\n"
        f"## 冲突点矩阵\n{conflicts_brief}\n\n"
        f"提出 2-4 条最强论据支持反方立场（id 命名 C-PRO-R{k}swap-NN）。"
        f"这是对你方真实论证强度的反向测试。"
    )
    swap_con_task = (
        f"⚠️ **位置交换轮 #{k}**：你（CON 阵营）现在被要求论证**对方（PRO）的立场**。\n\n"
        f"## 正方原立场（你现在要为它辩护）\n{ctx.cfg.pro_position}\n\n"
        f"## 反方原立场（你之前的位置；现在你要反驳它）\n{ctx.cfg.con_position}\n\n"
        f"## 冲突点矩阵\n{conflicts_brief}\n\n"
        f"提出 2-4 条最强论据支持正方立场（id 命名 C-CON-R{k}swap-NN）。"
    )

    if use_researcher:
        # 临时不重新检索（researcher 太贵）；让 synthesizer 自己用 disable_search=False
        # 走简化路径：PRO 角色用 con_synthesizer prompt（替对方说话）
        pro_swap_evidence = _run_researchers_for_side(ctx, Side.PRO, round_label, swap_pro_task)
        pro_swap_claims = _run_synthesizer_for_side(
            ctx, Side.PRO, round_label, pro_swap_evidence, swap_pro_task, round_num=k,
        )
        con_swap_evidence = _run_researchers_for_side(ctx, Side.CON, round_label, swap_con_task)
        con_swap_claims = _run_synthesizer_for_side(
            ctx, Side.CON, round_label, con_swap_evidence, swap_con_task, round_num=k,
        )
    else:
        # 单 lead 模式
        pro_submit = run_agent(
            actor=f"pro_lead_{round_label}",
            model=ctx.cfg.models["pro_lead"],
            system_prompt=_format_lead_system(ctx.pro_template, ctx.cfg, swap_pro_task),
            user_message=f"现在开始位置交换轮（{round_label}）。",
            corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=ctx.max_turns_lead,
            effort=ctx.agent_effort,
            cache_path=ctx.cache_dir / f"pro_lead_{round_label}.json",
            rate_limit_max_attempts=ctx.rl_max_attempts,
            rate_limit_sleep_sec=ctx.rl_sleep_sec,
            enable_web=ctx.enable_web_for_lead,
        )
        pro_swap_claims = parse_claims(pro_submit, Side.PRO, round_num=k)
        con_submit = run_agent(
            actor=f"con_lead_{round_label}",
            model=ctx.cfg.models["con_lead"],
            system_prompt=_format_lead_system(ctx.con_template, ctx.cfg, swap_con_task),
            user_message=f"现在开始位置交换轮（{round_label}）。",
            corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
            submit_tool_name="submit_claims",
            submit_schema_hint=SUBMIT_CLAIMS_SCHEMA_HINT,
            max_turns=ctx.max_turns_lead,
            effort=ctx.agent_effort,
            cache_path=ctx.cache_dir / f"con_lead_{round_label}.json",
            rate_limit_max_attempts=ctx.rl_max_attempts,
            rate_limit_sleep_sec=ctx.rl_sleep_sec,
            enable_web=ctx.enable_web_for_lead,
        )
        con_swap_claims = parse_claims(con_submit, Side.CON, round_num=k)

    # 标记 position_swapped=True
    for c in pro_swap_claims + con_swap_claims:
        c.position_swapped = True
    verify_claims_batch(pro_swap_claims, ctx.corpus, drop_unverified=False)
    verify_claims_batch(con_swap_claims, ctx.corpus, drop_unverified=False)
    ctx.persistence.save_claims(pro_swap_claims + con_swap_claims)

    swap_md = compose_round_md(k, pro_swap_claims, con_swap_claims, conflicts)
    swap_md = "# ⚠️ 位置交换轮（POSITION SWAP）\n\n" + swap_md
    swap_md_path = ctx.persistence.rounds_dir / f"round_{k:02d}_swap.md"
    swap_md_path.write_text(swap_md, encoding="utf-8")
    ctx.persistence.append_event("orchestrator", "position_swap_done", {
        "round": k,
        "pro_swap_count": len(pro_swap_claims),
        "con_swap_count": len(con_swap_claims),
    })


# ============================================================
#                      Phase 4: SCORING
# ============================================================

def _run_one_judge(ctx: RunContext, all_claims: list[Claim], actor: str,
                   seed: int) -> list[ClaimScore]:
    """跑一次评分 agent，返回 ClaimScore 列表。供主 panel 与 rescore 共用。"""
    anon_text, _reverse = _anonymize_claims(all_claims, seed=seed)
    judge_score_system = _safe_replace(ctx.judge_score_template, {
        "topic_question": ctx.cfg.topic_question,
        "anonymized_claims": anon_text,
    })
    scores_submit = run_agent(
        actor=actor,
        model=ctx.cfg.models["judge"],
        system_prompt=judge_score_system,
        user_message="请按系统提示对全部论据打分。",
        corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
        submit_tool_name="submit_scores",
        submit_schema_hint=SUBMIT_SCORES_SCHEMA_HINT,
        max_turns=ctx.max_turns_judge,
        effort=ctx.agent_effort,
        cache_path=ctx.cache_dir / f"{actor}.json",
        rate_limit_max_attempts=ctx.rl_max_attempts,
        rate_limit_sleep_sec=ctx.rl_sleep_sec,
    )
    return parse_scores(scores_submit, judge_id=actor, weights=ctx.weights)


def _format_judge_panel_data(scores: list[ClaimScore], all_claims: list[Claim]) -> str:
    """把 N judge 的评分组织成 Meta-Judge 可读的表格文本。"""
    judge_ids = sorted({s.judge_id for s in scores})
    side_by_claim = {c.id: c.side.value for c in all_claims}

    lines = [f"### Judge 总览（共 {len(judge_ids)} 个 judge）", ""]
    for jid in judge_ids:
        j_scores = [s for s in scores if s.judge_id == jid]
        pro_scores = [s for s in j_scores if side_by_claim.get(s.claim_id) == "PRO"]
        con_scores = [s for s in j_scores if side_by_claim.get(s.claim_id) == "CON"]
        pro_avg = sum(s.weighted_total for s in pro_scores) / len(pro_scores) if pro_scores else 0.0
        con_avg = sum(s.weighted_total for s in con_scores) / len(con_scores) if con_scores else 0.0
        all_avg = sum(s.weighted_total for s in j_scores) / len(j_scores) if j_scores else 0.0
        lines.append(f"- **{jid}**: 总均分 {all_avg:.2f}，PRO 均分 {pro_avg:.2f}，"
                     f"CON 均分 {con_avg:.2f}，PRO−CON = {(pro_avg - con_avg):+.2f}")
    lines.append("")

    lines.append("### 各 claim 的多 judge 评分（加权总分）")
    lines.append("")
    by_claim: dict[str, dict[str, float]] = {}
    for s in scores:
        by_claim.setdefault(s.claim_id, {})[s.judge_id] = s.weighted_total
    header = "| Claim | Side | " + " | ".join(judge_ids) + " | 中位数 | 极差 |"
    sep = "|---|---|" + "|".join(["---"] * len(judge_ids)) + "|---|---|"
    lines.append(header)
    lines.append(sep)
    for claim_id, jvs in sorted(by_claim.items()):
        side = side_by_claim.get(claim_id, "?")
        vals = [jvs.get(jid, 0.0) for jid in judge_ids]
        med = median(vals) if vals else 0.0
        spread = max(vals) - min(vals) if vals else 0.0
        cells = " | ".join(f"{v:.2f}" for v in vals)
        lines.append(f"| `{claim_id}` | {side} | {cells} | {med:.2f} | {spread:.2f} |")
    return "\n".join(lines)


def _run_scoring_phase(ctx: RunContext, all_claims: list[Claim]) -> list[ClaimScore]:
    """匿名盲审多维度打分。

    Phase 2 (1a): 支持 N judge 并行（不同 anonymize seed），用 _aggregate_scores
    中位数聚合。

    Phase 2 (1b): 多 judge 跑完后调一次 Meta-Judge audit。如果检测到系统性偏见，
    针对性 rescore 异常 judge（最多 1 次，硬约束）。Rescore 用新 cache key 与新
    seed，旧 score 留在 DB 但不进入聚合。

    向后兼容：
    - judge_count=1 时 actor 名为 "judge_score"，与 Phase 1 cache 完全兼容
    - judge_count>=2 时 actor 名为 "judge_score_1/2/..."，新 cache 命名空间
    - enable_meta_judge 默认 False；仅在 judge_count>=2 且配置启用时执行 audit
    """
    ctx.persistence.append_event("orchestrator", "phase_change", {"to": "SCORING"})
    judge_count = int(ctx.cfg.scoring.get("judge_count", 1))
    if judge_count < 1:
        judge_count = 1
    enable_meta_judge = bool(ctx.cfg.scoring.get("enable_meta_judge", False))

    # ---- Step 1: 跑 N 个 judge ----
    all_scores: list[ClaimScore] = []
    final_judge_ids: list[str] = []  # 进入聚合的 judge_id 列表
    for j in range(1, judge_count + 1):
        actor = "judge_score" if judge_count == 1 else f"judge_score_{j}"
        scores = _run_one_judge(ctx, all_claims, actor=actor, seed=42 + j)
        ctx.persistence.save_scores(scores)
        all_scores.extend(scores)
        final_judge_ids.append(actor)

    if judge_count > 1:
        ctx.persistence.append_event("orchestrator", "scoring_panel_done", {
            "judge_count": judge_count,
            "total_scores": len(all_scores),
            "claims_scored": len({s.claim_id for s in all_scores}),
        })

    # ---- Step 2: Meta-Judge audit（仅当 judge_count>=2 且启用时）----
    if enable_meta_judge and judge_count >= 2 and all_scores:
        ctx.persistence.append_event("orchestrator", "phase_change", {"to": "META_AUDIT"})
        try:
            meta_template = _load_prompt("meta_judge")
        except FileNotFoundError:
            meta_template = ""
        if meta_template:
            judge_panel_data = _format_judge_panel_data(all_scores, all_claims)
            meta_system = _safe_replace(meta_template, {
                "topic_question": ctx.cfg.topic_question,
                "judge_count": str(judge_count),
                "judge_panel_data": judge_panel_data,
            })
            meta_model = ctx.cfg.models.get("meta_judge", ctx.cfg.models.get("judge", "opus"))
            meta_submit = run_agent(
                actor="meta_judge",
                model=meta_model,
                system_prompt=meta_system,
                user_message="请按系统提示审查 judge panel 一致性并提交 audit 报告。",
                corpus=ctx.corpus, persistence=ctx.persistence, ledger=ctx.ledger,
                submit_tool_name="submit_meta_audit",
                submit_schema_hint=SUBMIT_META_AUDIT_SCHEMA_HINT,
                max_turns=ctx.max_turns_judge,
                effort=ctx.agent_effort,
                cache_path=ctx.cache_dir / "meta_judge.json",
                rate_limit_max_attempts=ctx.rl_max_attempts,
                rate_limit_sleep_sec=ctx.rl_sleep_sec,
            )
            audit = parse_meta_audit(meta_submit)
            if audit:
                ctx.persistence.append_event("meta_judge", "audit_report", audit)

                # ---- Step 3: rescore（最多 1 次，硬约束）----
                if (audit["rescore_needed"]
                        and audit["rescore_judge_ids"]):
                    for rescore_jid in audit["rescore_judge_ids"]:
                        if rescore_jid not in final_judge_ids:
                            continue
                        # 解析序号：判断 judge_score_2 对应 j=2
                        try:
                            j = int(rescore_jid.split("_")[-1])
                        except ValueError:
                            continue
                        v2_actor = f"{rescore_jid}_v2"
                        v2_scores = _run_one_judge(
                            ctx, all_claims, actor=v2_actor,
                            seed=42 + j + 100,  # 新 seed 避开原映射
                        )
                        ctx.persistence.save_scores(v2_scores)
                        all_scores.extend(v2_scores)
                        # 用 v2 替换 v1 在最终聚合集合中
                        final_judge_ids.remove(rescore_jid)
                        final_judge_ids.append(v2_actor)
                        ctx.persistence.append_event("orchestrator", "rescore_done", {
                            "original_judge": rescore_jid,
                            "new_judge": v2_actor,
                            "scores_count": len(v2_scores),
                        })

    # ---- Step 4: 过滤聚合用的 scores（rescore 后排除被替换的 v1）----
    final_scores = [s for s in all_scores if s.judge_id in final_judge_ids]
    ctx.persistence.append_event("orchestrator", "scoring_done", {
        "all_scores_count": len(all_scores),
        "final_scores_count": len(final_scores),
        "final_judge_ids": final_judge_ids,
        "rescore_attempted": len(all_scores) > len(final_scores),
    })
    return final_scores


# ============================================================
#                      Phase 5: REPORT
# ============================================================

def _run_report_phase(ctx: RunContext, run_id: str, conflicts: list[ConflictPoint],
                      all_claims: list[Claim], scores: list[ClaimScore],
                      debate_break_reason: Optional[str]) -> dict[str, Any]:
    """聚合评分、判 verdict、写 final_report.md。返回 run summary。"""
    ctx.persistence.append_event("orchestrator", "phase_change", {"to": "REPORT"})
    fs = _aggregate_scores(scores, all_claims, ctx.weights)
    fs = _apply_thresholds(fs, ctx.cfg.scoring)

    # 从事件流读取 meta-judge audit（如有）以传给 report
    meta_audit = _read_latest_meta_audit(ctx.persistence)

    final_md = compose_final_report(
        cfg=ctx.cfg, run_id=run_id, conflicts=conflicts,
        all_claims=all_claims, scores=scores, final_scores=fs,
        ledger=ctx.ledger, debate_break_reason=debate_break_reason,
        meta_audit=meta_audit,
    )
    ctx.persistence.write_md("final_report.md", final_md)
    ctx.persistence.append_event("orchestrator", "run_done", {
        "verdict": fs.verdict_class.value,
        "pro_avg": fs.pro.weighted_avg, "con_avg": fs.con.weighted_avg,
        "tokens_total": ctx.ledger.total,
        "cost_usd": round(ctx.ledger.total_cost_usd, 4),
    })
    return {
        "run_id": run_id,
        "verdict": fs.verdict_class.value,
        "leaning": fs.leaning.value if fs.leaning else None,
        "pro_avg": fs.pro.weighted_avg,
        "con_avg": fs.con.weighted_avg,
        "tokens": ctx.ledger.summary(),
        "claim_count": len(all_claims),
        "score_count": len(scores),
    }


# ============================================================
#                      main pipeline
# ============================================================

def run_truth_crucible(cfg: Config, run_id: str, run_path: Path) -> dict[str, Any]:
    """五阶段流水线：PROPOSE → CONFLICT → DEBATE_LOOP → SCORING → REPORT。"""
    ctx = _build_run_context(cfg, run_path, run_id)
    pro_claims, con_claims = _run_propose_phase(ctx)
    conflicts = _run_conflict_phase(ctx, pro_claims, con_claims)
    debate_break_reason = _run_debate_loop(ctx, conflicts, pro_claims, con_claims)
    all_claims = ctx.persistence.get_all_claims()
    scores = _run_scoring_phase(ctx, all_claims)
    return _run_report_phase(ctx, run_id, conflicts, all_claims, scores, debate_break_reason)
