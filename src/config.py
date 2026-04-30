"""配置加载与运行 ID 生成。"""
from __future__ import annotations

import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")


class Config:
    def __init__(self, raw: dict[str, Any], config_path: Path):
        self.raw = raw
        self.config_path = config_path
        self.repo_root = REPO_ROOT
        self.corpus_root = (REPO_ROOT / raw["corpus"]["root"]).resolve()

    @classmethod
    def load(cls, path: Path | str) -> "Config":
        path = Path(path)
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
        return cls(raw, path)

    @property
    def topic_question(self) -> str:
        return self.raw["topic"]["question"].strip()

    @property
    def pro_position(self) -> str:
        return self.raw["topic"]["pro_position"].strip()

    @property
    def con_position(self) -> str:
        return self.raw["topic"]["con_position"].strip()

    @property
    def topic_context(self) -> str:
        return self.raw["topic"].get("context", "").strip()

    @property
    def classes(self) -> dict[str, dict]:
        return self.raw["corpus"]["classes"]

    @property
    def analysis_suffix(self) -> str:
        return self.raw["corpus"]["analysis_suffix"]

    @property
    def models(self) -> dict[str, str]:
        return self.raw["models"]

    @property
    def protocol(self) -> dict:
        return self.raw["protocol"]

    @property
    def scoring(self) -> dict:
        return self.raw["scoring"]

    @property
    def budget(self) -> dict:
        return self.raw["budget"]


def new_run_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def run_dir(run_id: str) -> Path:
    p = REPO_ROOT / "runs" / run_id
    (p / "rounds").mkdir(parents=True, exist_ok=True)
    return p
