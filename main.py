#!/usr/bin/env python3
"""Truth Crucible 入口（基于 Claude Agent SDK，使用 Claude Code 登录态）。

用法：
    python main.py                          # 用 config/topic.yaml 默认议题
    python main.py --topic config/x.yaml    # 指定议题文件
    python main.py --rounds 2               # 临时覆盖 max_rounds
    python main.py --dry-run                # 仅校验语料库与配置
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from src.config import Config, new_run_id, run_dir
from src.corpus import Corpus
from src.orchestrator import run_truth_crucible


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    here = Path(__file__).resolve().parent
    p.add_argument("--topic", type=Path, default=here / "config" / "topic.yaml",
                   help="议题 YAML 路径")
    p.add_argument("--rounds", type=int, default=None,
                   help="覆盖 protocol.max_rounds")
    p.add_argument("--dry-run", action="store_true",
                   help="仅校验语料库与配置")
    p.add_argument("--no-cli-check", action="store_true",
                   help="跳过 claude CLI 可用性检查")
    p.add_argument("--resume", type=str, default=None, metavar="RUN_ID",
                   help="续跑指定 run_id；其 cache/ 目录中已完成阶段会自动跳过")
    return p.parse_args()


def check_claude_cli() -> tuple[bool, str]:
    """检查本机是否安装并登录 Claude Code CLI。"""
    cli = shutil.which("claude")
    if not cli:
        return False, (
            "未在 PATH 中找到 `claude` 命令。请先安装 Claude Code（npm i -g @anthropic-ai/claude-code）"
            "或访问 https://docs.claude.com 获取安装说明。"
        )
    return True, cli


def main() -> int:
    args = parse_args()
    cfg = Config.load(args.topic)
    if args.rounds is not None:
        cfg.raw["protocol"]["max_rounds"] = args.rounds

    print(f"[truth-crucible] 议题：{cfg.topic_question}")
    print(f"[truth-crucible] 语料库根：{cfg.corpus_root}")

    # 校验语料库
    corpus = Corpus(cfg.corpus_root, cfg.classes, cfg.analysis_suffix)
    by_class: dict[str, int] = {}
    for f in corpus.files.values():
        by_class[f.classification] = by_class.get(f.classification, 0) + 1
    print(f"[truth-crucible] 语料库文件总数：{len(corpus.files)}")
    for cls, n in by_class.items():
        print(f"    - {cls}: {n} files")

    if not corpus.files:
        print("[truth-crucible] 错误：语料库为空。", file=sys.stderr)
        return 1

    # 校验 claude CLI
    if not args.no_cli_check:
        ok, msg = check_claude_cli()
        if not ok:
            print(f"[truth-crucible] {msg}", file=sys.stderr)
            return 2
        print(f"[truth-crucible] 已检测到 claude CLI：{msg}")

    if args.dry_run:
        print("[truth-crucible] dry-run 完成。")
        return 0

    if args.resume:
        run_id = args.resume
        rp = run_dir(run_id)   # 已存在则直接复用
        cache_dir = rp / "cache"
        cached = sorted(cache_dir.glob("*.json")) if cache_dir.exists() else []
        print(f"[truth-crucible] RESUME run_id={run_id}")
        print(f"[truth-crucible] 已缓存阶段：{[p.stem for p in cached] or '（无）'}")
    else:
        run_id = new_run_id()
        rp = run_dir(run_id)
        print(f"[truth-crucible] Run ID：{run_id}")
    print(f"[truth-crucible] 输出目录：{rp}")

    summary = run_truth_crucible(cfg, run_id, rp)
    print("\n=== Run Summary ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n报告：{rp / 'final_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
