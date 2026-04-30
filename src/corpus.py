"""语料库索引与读取。

按 topic.yaml 中 corpus.classes 的目录结构扫描，区分原始书籍 vs 分析文件，
并暴露 list / read_excerpt / search 三个能力供 agent 通过 tool-use 调用。

简繁字处理：本仓库语料库简繁混杂（约 1/2 简体 / 1/2 繁体）。search_corpus
会自动把查询同时展开为简体与繁体两个版本去搜，并去重合并结果。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    import zhconv  # type: ignore
    _HAS_ZHCONV = True
except ImportError:
    _HAS_ZHCONV = False


def _expand_query_variants(q: str) -> list[str]:
    """把一个查询展开为 [简体, 繁体]（如不同），用于 grep 双向匹配。"""
    if not _HAS_ZHCONV:
        return [q]
    s = zhconv.convert(q, "zh-hans")
    t = zhconv.convert(q, "zh-hant")
    out = [q]
    for v in (s, t):
        if v and v != q and v not in out:
            out.append(v)
    return out


@dataclass
class CorpusFile:
    file_id: str            # 相对于 corpus_root 的 POSIX 路径
    abs_path: Path
    classification: str     # PRO / CON / CRITICAL_OF_BOTH ...
    is_analysis: bool       # True = 自产的批判性分析文件
    line_count: int
    title: str              # 推断的书名（去后缀）

    def to_dict(self) -> dict:
        return {
            "file_id": self.file_id,
            "classification": self.classification,
            "is_analysis": self.is_analysis,
            "line_count": self.line_count,
            "title": self.title,
        }


class Corpus:
    def __init__(self, corpus_root: Path, classes: dict[str, dict], analysis_suffix: str):
        self.root = Path(corpus_root).resolve()
        self.classes = classes
        self.analysis_suffix = analysis_suffix
        self.files: dict[str, CorpusFile] = {}
        self._scan()

    def _scan(self) -> None:
        for cls_name, cls_cfg in self.classes.items():
            sub = self.root / cls_cfg["dir"]
            if not sub.exists():
                continue
            for f in sorted(sub.iterdir()):
                if not f.is_file():
                    continue
                if f.suffix.lower() != ".md":
                    # MVP 只索引 .md；docx/pdf 需要预转
                    continue
                rel = f.relative_to(self.root).as_posix()
                line_count = self._count_lines(f)
                is_analysis = f.name.endswith(self.analysis_suffix)
                title = f.stem.replace(self.analysis_suffix.rstrip(".md"), "")
                self.files[rel] = CorpusFile(
                    file_id=rel,
                    abs_path=f,
                    classification=cls_name,
                    is_analysis=is_analysis,
                    line_count=line_count,
                    title=title,
                )

    @staticmethod
    def _count_lines(p: Path) -> int:
        try:
            with p.open("rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    # ----- agent-facing tools -----

    def list_corpus(self, classification: Optional[str] = None,
                    only_analysis: Optional[bool] = None) -> list[dict]:
        out: list[dict] = []
        for f in self.files.values():
            if classification and f.classification != classification:
                continue
            if only_analysis is not None and f.is_analysis != only_analysis:
                continue
            out.append(f.to_dict())
        return out

    def read_excerpt(self, file_id: str, line_start: int, line_end: int,
                     max_lines: int = 200) -> str:
        if file_id not in self.files:
            raise KeyError(f"Unknown file_id: {file_id}")
        f = self.files[file_id]
        line_start = max(1, int(line_start))
        line_end = max(line_start, int(line_end))
        if line_end - line_start + 1 > max_lines:
            line_end = line_start + max_lines - 1
        with f.abs_path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        chunk = lines[line_start - 1 : line_end]
        return "".join(chunk)

    def search_corpus(self, query: str, classification: Optional[str] = None,
                      only_analysis: Optional[bool] = None,
                      max_hits: int = 30) -> list[dict]:
        """简繁双向子串搜索。

        查询会自动展开为 [原始, 简体, 繁体] 三种形式（zhconv 转换；如无 zhconv 则只用原始）。
        每命中行只算一次（按 file_id+line 去重），合并后返回。
        """
        if not query or len(query.strip()) < 2:
            return []
        variants = _expand_query_variants(query.strip())
        # 把所有变体合并成一个 alternation 正则，一次扫描搞定
        combined = re.compile("|".join(re.escape(v) for v in variants))
        seen: set[tuple[str, int]] = set()
        hits: list[dict] = []
        for f in self.files.values():
            if classification and f.classification != classification:
                continue
            if only_analysis is not None and f.is_analysis != only_analysis:
                continue
            try:
                with f.abs_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for i, line in enumerate(fh, start=1):
                        m = combined.search(line)
                        if m:
                            key = (f.file_id, i)
                            if key in seen:
                                continue
                            seen.add(key)
                            hits.append({
                                "file_id": f.file_id,
                                "classification": f.classification,
                                "line": i,
                                "matched_variant": m.group(0),
                                "preview": line.strip()[:160],
                            })
                            if len(hits) >= max_hits:
                                return hits
            except OSError:
                continue
        return hits
