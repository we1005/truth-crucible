"""引用真实性校验：cite-or-lose。

agent 给出 {file_id, line_start, line_end, excerpt}；
本模块从 corpus 实际拉那段文本，做归一化子串匹配。匹配失败 → verify_failure_reason 标记。

简繁字处理：归一化时把 excerpt 与原文都转成简体后再匹配，避免 agent 在转写
过程中无意识做简繁切换导致校验误判。
"""
from __future__ import annotations

import re
from typing import Optional

from .corpus import Corpus
from .models import Claim, Evidence

try:
    import zhconv  # type: ignore
    _HAS_ZHCONV = True
except ImportError:
    _HAS_ZHCONV = False


_NORMALIZE_RE = re.compile(r"\s+")


def _normalize(s: str) -> str:
    """去除空白 + 全角空格 + 简繁统一为简体。"""
    s = _NORMALIZE_RE.sub("", s)
    s = s.replace("　", "")  # 全角空格
    if _HAS_ZHCONV:
        try:
            s = zhconv.convert(s, "zh-hans")
        except Exception:
            pass
    return s


def verify_evidence(ev: Evidence, corpus: Corpus, min_match_chars: int = 12) -> Evidence:
    """对单条证据做校验，原地修改 verified 与 verify_failure_reason。

    Web 来源（file_id 以 http(s):// 开头 或 source_class=WEB）：跳过本地 grep 校验，
    但要求 excerpt 长度 ≥ min_match_chars 且 file_id 是合法 URL，记为 verified=True
    （由 judge 在 evidence_strength 维度主观降权，因为外部源可信度低于一手语料）。
    """
    try:
        # Web 来源旁路
        from .models import SourceClass
        is_web = (
            ev.source_class == SourceClass.WEB
            or (ev.file_id or "").startswith(("http://", "https://"))
        )
        if is_web:
            if not (ev.file_id or "").startswith(("http://", "https://")):
                ev.verified = False
                ev.verify_failure_reason = "WEB 来源 file_id 必须是 http(s):// 开头的 URL"
                return ev
            if len(_normalize(ev.excerpt or "")) < min_match_chars:
                ev.verified = False
                ev.verify_failure_reason = f"WEB excerpt 过短（< {min_match_chars} 字）"
                return ev
            ev.verified = True
            ev.verify_failure_reason = None
            return ev

        if ev.file_id not in corpus.files:
            ev.verified = False
            ev.verify_failure_reason = f"file_id 不存在于语料库：{ev.file_id}"
            return ev
        actual = corpus.read_excerpt(ev.file_id, ev.line_start, ev.line_end, max_lines=400)
        actual_n = _normalize(actual)
        excerpt_n = _normalize(ev.excerpt or "")
        if len(excerpt_n) < min_match_chars:
            ev.verified = False
            ev.verify_failure_reason = f"excerpt 过短（归一化后 {len(excerpt_n)} 字 < {min_match_chars}），无法可靠校验"
            return ev
        # 取 excerpt 的前 min_match_chars*2 个字符作为锚点搜索
        anchor = excerpt_n[: max(min_match_chars * 2, 24)]
        if anchor in actual_n:
            ev.verified = True
            ev.verify_failure_reason = None
            return ev
        # 退一步：取 excerpt 中段
        mid = len(excerpt_n) // 2
        anchor2 = excerpt_n[max(0, mid - 12) : mid + 12]
        if anchor2 and anchor2 in actual_n:
            ev.verified = True
            ev.verify_failure_reason = None
            return ev
        ev.verified = False
        ev.verify_failure_reason = (
            f"excerpt 锚点未在 {ev.file_id}:{ev.line_start}-{ev.line_end} 中找到。"
            f"可能是行号错误或 agent 编造文本。"
        )
        return ev
    except Exception as e:
        ev.verified = False
        ev.verify_failure_reason = f"校验异常：{e!r}"
        return ev


def verify_claim(claim: Claim, corpus: Corpus, drop_unverified: bool = True) -> Claim:
    """校验 claim 中所有 evidence。drop_unverified=True 时丢弃未通过的证据。"""
    new_ev: list[Evidence] = []
    for ev in claim.evidence:
        verify_evidence(ev, corpus)
        if ev.verified or not drop_unverified:
            new_ev.append(ev)
    claim.evidence = new_ev
    return claim


def verify_claims_batch(claims: list[Claim], corpus: Corpus,
                        drop_unverified: bool = True) -> dict:
    """批量校验，返回统计信息。"""
    total_ev = 0
    verified_ev = 0
    rejected_ev = 0
    rejected_examples: list[dict] = []
    for c in claims:
        original_count = len(c.evidence)
        verify_claim(c, corpus, drop_unverified=False)
        total_ev += original_count
        for ev in c.evidence:
            if ev.verified:
                verified_ev += 1
            else:
                rejected_ev += 1
                if len(rejected_examples) < 10:
                    rejected_examples.append({
                        "claim_id": c.id,
                        "file_id": ev.file_id,
                        "lines": f"{ev.line_start}-{ev.line_end}",
                        "reason": ev.verify_failure_reason,
                        "excerpt_preview": (ev.excerpt or "")[:80],
                    })
        if drop_unverified:
            c.evidence = [e for e in c.evidence if e.verified]
    return {
        "total_evidence": total_ev,
        "verified": verified_ev,
        "rejected": rejected_ev,
        "rejection_rate": rejected_ev / total_ev if total_ev else 0.0,
        "rejected_examples": rejected_examples,
    }
