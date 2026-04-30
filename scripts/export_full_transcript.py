#!/usr/bin/env python3
"""导出完整辩论纪要：每条论据 + 全部 evidence 原文 + 分维度评分 + 评注。

用法：
    python scripts/export_full_transcript.py <run_id>
    python scripts/export_full_transcript.py 20260429-224211-42d146
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def main(run_id: str) -> int:
    run_dir = REPO_ROOT / "runs" / run_id
    if not run_dir.exists():
        print(f"未找到 run_id：{run_id}", file=sys.stderr)
        return 1

    db_path = run_dir / "claims.db"
    out_path = run_dir / "full_transcript.md"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # 加载 events.jsonl 获取议题信息
    events_path = run_dir / "events.jsonl"
    topic_question = ""
    if events_path.exists():
        with events_path.open("r", encoding="utf-8") as f:
            for line in f:
                e = json.loads(line)
                if e.get("type") == "run_start":
                    topic_question = e.get("payload", {}).get("topic", "")
                    break

    # ---- 加载所有数据 ----
    claims = [dict(r) for r in conn.execute("SELECT * FROM claims ORDER BY side, round, id").fetchall()]
    evidence = [dict(r) for r in conn.execute("SELECT * FROM evidence ORDER BY claim_id, ord").fetchall()]
    conflicts = [dict(r) for r in conn.execute("SELECT * FROM conflicts ORDER BY id").fetchall()]
    scores = [dict(r) for r in conn.execute("SELECT * FROM scores").fetchall()]

    # 索引
    ev_by_claim: dict[str, list[dict]] = {}
    for ev in evidence:
        ev_by_claim.setdefault(ev["claim_id"], []).append(ev)

    sc_by_claim: dict[str, list[dict]] = {}
    for s in scores:
        sc_by_claim.setdefault(s["claim_id"], []).append(s)

    # 评分维度名
    DIMS = ["factuality", "validity", "evidence_strength", "responsiveness", "novelty", "robustness"]

    # ---- 构造 Markdown ----
    lines: list[str] = []
    a = lines.append

    a(f"# 完整辩论纪要")
    a("")
    a(f"**Run ID**：`{run_id}`")
    a("")
    if topic_question:
        a(f"**议题**：{topic_question}")
    a("")

    # 总览
    pro_claims = [c for c in claims if c["side"] == "PRO"]
    con_claims = [c for c in claims if c["side"] == "CON"]
    a(f"## 总览")
    a("")
    a(f"- 论据总数：{len(claims)}（PRO {len(pro_claims)} · CON {len(con_claims)}）")
    a(f"- 证据总数：{len(evidence)}（通过校验：{sum(ev['verified'] for ev in evidence)}）")
    a(f"- 冲突点：{len(conflicts)}")
    a(f"- 评分记录：{len(scores)}（{len({s['judge_id'] for s in scores})} 位 judge）")
    a("")

    # ---- 冲突点矩阵 ----
    a("---")
    a("")
    a("## 一、冲突点矩阵")
    a("")
    a("| ID | 性质 | 描述 |")
    a("|----|------|------|")
    for c in conflicts:
        a(f"| {c['id']} | {c['nature']} | {c['description']} |")
    a("")

    # 每个冲突点对应的论据
    for c in conflicts:
        data = json.loads(c["data"])
        pro_ids = data.get("pro_claim_ids", [])
        con_ids = data.get("con_claim_ids", [])
        a(f"### {c['id']}")
        a(f"**{c['description']}**")
        a("")
        if pro_ids:
            a(f"- PRO 涉及论据：{', '.join(pro_ids)}")
        if con_ids:
            a(f"- CON 涉及论据：{', '.join(con_ids)}")
        a("")

    # ---- 按方按轮次列论据 ----
    def render_claim(c: dict) -> None:
        data = json.loads(c["data"])
        evs = ev_by_claim.get(c["id"], [])
        scs = sc_by_claim.get(c["id"], [])

        a(f"### {c['id']}")
        a("")
        a(f"**主张**：{c['text']}")
        a("")
        a(f"**置信度**：{c.get('confidence', 0):.2f}")
        a("")

        logic = data.get("logic_chain", [])
        if logic:
            a("**逻辑链**：")
            for i, step in enumerate(logic, 1):
                a(f"{i}. {step}")
            a("")

        targets = data.get("targets", [])
        if targets:
            a(f"**回应对象**：{', '.join(targets)}")
            a("")

        if c.get("vulnerability"):
            a(f"**主动声明的弱点**：{c['vulnerability']}")
            a("")

        # 证据
        a(f"**证据（{sum(1 for ev in evs if ev['verified'])} / {len(evs)} 通过校验）**：")
        a("")
        for i, ev in enumerate(evs, 1):
            tag = "✅" if ev["verified"] else "❌"
            src = ev.get("source_class", "UNKNOWN")
            a(f"#### {tag} 证据 {i}：`{ev['file_id']}:{ev['line_start']}-{ev['line_end']}` *[{src}]*")
            a("")
            excerpt = (ev.get("excerpt") or "").strip()
            if excerpt:
                a("```")
                a(excerpt)
                a("```")
                a("")
            if not ev["verified"] and ev.get("verify_failure_reason"):
                a(f"> ⚠️ **校验失败**：{ev['verify_failure_reason']}")
                a("")

        # 评分
        if scs:
            a("**多维度评分**：")
            a("")
            a("| Judge | factuality | validity | evidence | responsiveness | novelty | robustness | 加权总分 |")
            a("|-------|-----------|----------|----------|----------------|---------|------------|---------|")
            for s in scs:
                sd = json.loads(s["data"])
                vals = [sd.get(d, {}).get("value", 0) for d in DIMS]
                row = f"| {s['judge_id']} | "
                row += " | ".join(f"{v:.1f}" for v in vals)
                row += f" | **{s['weighted_total']:.2f}** |"
                a(row)
            a("")

            # 评分理由（取第一个 judge 的 comments）
            sd = json.loads(scs[0]["data"])
            comments = []
            for d in DIMS:
                cm = sd.get(d, {}).get("comment", "").strip()
                if cm:
                    comments.append(f"- **{d}**：{cm}")
            if comments:
                a("**评分理由**：")
                a("")
                for cm in comments:
                    a(cm)
                a("")
        a("")

    a("---")
    a("")
    a("## 二、PROPOSE 阶段（Round 0）")
    a("")
    a("### 2.1 正方初始论据")
    a("")
    for c in [c for c in pro_claims if c["round"] == 0]:
        render_claim(c)

    a("### 2.2 反方初始论据")
    a("")
    for c in [c for c in con_claims if c["round"] == 0]:
        render_claim(c)

    # DEBATE 各轮
    max_round = max((c["round"] for c in claims), default=0)
    for k in range(1, max_round + 1):
        a("---")
        a("")
        a(f"## 三、DEBATE 第 {k} 轮")
        a("")
        a(f"### 3.{k}.1 正方")
        a("")
        for c in [c for c in pro_claims if c["round"] == k]:
            render_claim(c)
        a(f"### 3.{k}.2 反方")
        a("")
        for c in [c for c in con_claims if c["round"] == k]:
            render_claim(c)

    # ---- 评分汇总 ----
    a("---")
    a("")
    a("## 四、评分汇总（按加权总分降序）")
    a("")
    all_with_scores = []
    for c in claims:
        scs = sc_by_claim.get(c["id"], [])
        if scs:
            avg = sum(s["weighted_total"] for s in scs) / len(scs)
            all_with_scores.append((c, avg))
    all_with_scores.sort(key=lambda x: -x[1])

    a("| 排名 | 论据 ID | 方 | 轮次 | 加权总分 | 主张摘要 |")
    a("|------|---------|----|----|---------|----------|")
    for rank, (c, avg) in enumerate(all_with_scores, 1):
        text = c["text"][:50].replace("|", "\\|")
        a(f"| {rank} | `{c['id']}` | **{c['side']}** | R{c['round']} | **{avg:.2f}** | {text}... |")
    a("")

    pro_total = sum(avg for c, avg in all_with_scores if c["side"] == "PRO")
    con_total = sum(avg for c, avg in all_with_scores if c["side"] == "CON")
    pro_n = sum(1 for c, _ in all_with_scores if c["side"] == "PRO")
    con_n = sum(1 for c, _ in all_with_scores if c["side"] == "CON")
    a(f"### 加权聚合")
    a("")
    a(f"- **PRO 加权总分**：{pro_total:.2f}（{pro_n} 条论据，均分 {pro_total/pro_n:.2f}）")
    a(f"- **CON 加权总分**：{con_total:.2f}（{con_n} 条论据，均分 {con_total/con_n:.2f}）")
    a(f"- **均分差距 (PRO - CON)**：{(pro_total/pro_n - con_total/con_n):+.2f}")
    a("")

    # 写入
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"✓ 已导出：{out_path}")
    print(f"  - 文件大小：{out_path.stat().st_size:,} 字节")
    print(f"  - 行数：{len(lines)}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法：python scripts/export_full_transcript.py <run_id>", file=sys.stderr)
        sys.exit(1)
    sys.exit(main(sys.argv[1]))
