"""数据模型：claim、evidence、conflict、score、event。"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class Side(str, Enum):
    PRO = "PRO"
    CON = "CON"
    NEUTRAL = "NEUTRAL"


class Phase(str, Enum):
    INIT = "INIT"
    PROPOSE = "PROPOSE"
    CONFLICT = "CONFLICT"
    DEBATE = "DEBATE"
    SCORING = "SCORING"
    REPORT = "REPORT"
    DONE = "DONE"


class VerdictClass(str, Enum):
    RESOLVED = "RESOLVED"
    CONTESTED_BUT_LEANING = "CONTESTED_BUT_LEANING"
    UNRESOLVED = "UNRESOLVED"


class SourceClass(str, Enum):
    PRIMARY_SOURCE = "PRIMARY_SOURCE"
    ACADEMIC = "ACADEMIC"
    JOURNALISM = "JOURNALISM"
    POLEMIC = "POLEMIC"
    ANALYSIS = "ANALYSIS"   # 本仓库自产的批判性分析文件
    WEB = "WEB"             # 来自 WebSearch / WebFetch 的外部网页
    UNKNOWN = "UNKNOWN"


class Evidence(BaseModel):
    """单条证据：必须可被 verify.py 校验。"""
    file_id: str           # 相对路径，例如 "支持/反抗的共同体.md"
    line_start: int
    line_end: int
    excerpt: str           # 直接拷贝的原文片段（前 200 字）；用于校验
    source_class: SourceClass = SourceClass.UNKNOWN
    verified: bool = False
    verified_at: Optional[datetime] = None
    verify_failure_reason: Optional[str] = None


class Claim(BaseModel):
    """单条论据。"""
    id: str
    side: Side
    round: int             # 0 = PROPOSE 阶段；1+ = DEBATE 第 K 轮
    text: str              # 主张本身
    evidence: list[Evidence] = Field(default_factory=list)
    logic_chain: list[str] = Field(default_factory=list)  # 步骤化推理
    vulnerability: str = ""   # 主动声明的本论据弱点
    targets: list[str] = Field(default_factory=list)      # 反驳哪些 claim_id
    confidence: float = 0.5   # 0-1
    emitted_at: datetime = Field(default_factory=datetime.utcnow)
    # Phase 2 (4): 位置交换标记
    # True 表示这条 claim 是在"立场互换"轮产出的——即 PRO 角色在打 CON 立场
    # （或反之）。这些 claim 不进入主评分聚合，仅在 final_report 单独展示对比。
    position_swapped: bool = False


class ConflictPoint(BaseModel):
    """裁判提取的冲突点。"""
    id: str
    description: str
    pro_claim_ids: list[str] = Field(default_factory=list)
    con_claim_ids: list[str] = Field(default_factory=list)
    nature: str = ""          # "factual" / "valuation" / "interpretive"


class DimensionScore(BaseModel):
    value: float          # 0-5
    comment: str = ""


class ClaimScore(BaseModel):
    claim_id: str
    judge_id: str
    factuality: DimensionScore
    validity: DimensionScore
    evidence_strength: DimensionScore
    responsiveness: DimensionScore
    novelty: DimensionScore
    robustness: DimensionScore
    weighted_total: float


class SideAggregate(BaseModel):
    side: Side
    claim_count: int
    verified_evidence_count: int
    rejected_evidence_count: int
    weighted_total: float        # 该方所有论据加权总分之和
    weighted_avg: float          # 平均分


class FinalScores(BaseModel):
    pro: SideAggregate
    con: SideAggregate
    gap: float                   # pro.weighted_total - con.weighted_total
    verdict_class: VerdictClass
    leaning: Optional[Side] = None    # 若非 RESOLVED 而 leaning，记录倾向方


class Event(BaseModel):
    """事件流的一条记录。"""
    ts: datetime = Field(default_factory=datetime.utcnow)
    actor: str
    type: str
    payload: dict = Field(default_factory=dict)
