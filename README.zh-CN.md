<div align="center">

# Truth Crucible · 真相熔炉

[![English](https://img.shields.io/badge/lang-English-blue?style=for-the-badge)](./README.md) [![中文](https://img.shields.io/badge/lang-中文-red?style=for-the-badge&logoColor=white)](./README.zh-CN.md)

**基于本地语料库 + 多智能体对抗辩论 + 引用强校验的争议性议题深度推理引擎**

[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Claude Agent SDK](https://img.shields.io/badge/Claude%20Agent%20SDK-0.97+-D97757)](https://github.com/anthropics/claude-agent-sdk-python)
[![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Status](https://img.shields.io/badge/status-Phase%201%20MVP-green)]()
[![License](https://img.shields.io/badge/license-MIT-yellow)](./LICENSE)

> **不是问 LLM "你认为 X 对吗"——而是逼两个 LLM 用你的语料库，把这个问题打到地上。**

</div>

---

## 一、Why · 设计哲学

### 一句话

把一个有争议的社会/哲学议题，丢进一个**多 agent 对抗辩论场**，让正反双方各自从你预先分类的语料库里**带着引用**打架，由独立裁判**匿名盲审**打分，最后输出 `verdict_class + 多维分数 + 完整审计轨迹`。

### 它解决的本质问题

LLM 直接回答争议性问题会犯三种错：

| 朴素问法 | 失败模式 |
|---------|---------|
| "X 议题哪方对？" | 沿用训练数据里的多数派立场，把价值争议伪装成事实结论 |
| "正反方各 5 条理由" | 对称罗列，看似中立，实则不区分论据强弱 |
| "你来辩论，给我结论" | 同一模型自我对话，过早收敛到中位数答案（DoT 问题） |

Truth Crucible 的应对：

```
▎ Cite-or-lose       每条论据必须附 {file, lines, excerpt}，grep 校验失败立刻丢弃
▎ 匿名盲审            judge 看到的是 Side_A / Side_B 不知谁是 PRO/CON
▎ 三档 verdict        RESOLVED / CONTESTED_BUT_LEANING / UNRESOLVED 拒绝伪二元
▎ 多维度评分          factuality / validity / evidence / responsiveness / novelty / robustness
▎ 主动声明 vulnerability  agent 必须自陈本论据弱点；诚实加分（robustness 维度）
```

### 它**不**做的事情

- **不**给最终的"真理"——给的是某个评分框架下的相对得分
- **不**消除偏见——但把它**结构化、可追溯、可审计**
- **不**靠强化学习训练——纯 prompt + 协议 + 工具
- **不**是单纯多轮对话——是带状态机、引用校验、缓存恢复的工业流水线

---

## 二、How · 系统架构

### 主流程：状态机驱动的五阶段流水线

```mermaid
flowchart LR
    INIT([INIT<br/>加载语料库]) --> PROPOSE
    PROPOSE([PROPOSE<br/>双方各立 N 条论据]) --> CONFLICT
    CONFLICT([CONFLICT<br/>裁判抽冲突点]) --> DEBATE
    DEBATE([DEBATE × K 轮<br/>交替推进/反驳]) --> SCORING
    SCORING([SCORING<br/>匿名盲审多维打分]) --> REPORT
    REPORT([REPORT<br/>verdict + 评分 + 局限性])

    DEBATE -.收敛检测.-> SCORING
    DEBATE -.预算熔断.-> SCORING

    style PROPOSE fill:#e3f2fd
    style CONFLICT fill:#fff3e0
    style DEBATE fill:#f3e5f5
    style SCORING fill:#e8f5e9
    style REPORT fill:#fce4ec
```

### 角色与工具

```mermaid
flowchart TB
    subgraph orch["Orchestrator"]
        SM["状态机 / 持久化 / 熔断"]
    end

    subgraph pro["PRO Side"]
        PL["Pro Lead<br/>opus/sonnet"]
    end

    subgraph con["CON Side"]
        CL["Con Lead<br/>opus/sonnet"]
    end

    subgraph judges["Judges"]
        JC["Judge: Conflict<br/>opus"]
        JS["Judge: Score<br/>opus"]
    end

    subgraph tools["Tools (in-process MCP)"]
        T1["list_corpus"]
        T2["search_corpus<br/>(简繁双向)"]
        T3["read_excerpt"]
        T4["submit_claims/conflicts/scores"]
        T5["WebSearch/WebFetch (可选)"]
    end

    subgraph storage["Storage"]
        E[("events.jsonl<br/>事件流")]
        D[("claims.db<br/>SQLite")]
        M["round_K.md<br/>final_report.md"]
        C["cache/*.json<br/>(resume)"]
    end

    SM --> PL
    SM --> CL
    SM --> JC
    SM --> JS

    PL --> T1
    PL --> T2
    PL --> T3
    PL --> T4
    PL --> T5
    CL --> T1
    CL --> T2
    CL --> T3
    CL --> T4
    CL --> T5

    JC --> T1
    JC --> T2
    JC --> T3
    JC --> T4
    JS --> T1
    JS --> T2
    JS --> T3
    JS --> T4

    PL --> E
    CL --> E
    JC --> E
    JS --> E
    PL --> D
    CL --> D
    JC --> D
    JS --> D
    SM --> M
    SM --> C
```

### 数据流：一条论据从产出到评分

```mermaid
sequenceDiagram
    participant A as Lead Agent
    participant T as MCP Tools
    participant V as Verifier
    participant DB as SQLite
    participant J as Judge

    A->>T: search_corpus("background checks")
    T-->>A: hits + 行号
    A->>T: read_excerpt(file, 12, 35)
    T-->>A: 原文文本
    A->>T: submit_claims({claim, evidence, logic_chain})
    T->>V: 校验每条 evidence
    V->>V: grep excerpt in (file:line_start..line_end)
    V-->>DB: claim + evidence(verified=T/F)
    Note over DB: 全部论据完成
    DB->>J: 匿名化（PRO/CON → A/B）
    J->>J: 6 维度盲审打分
    J-->>DB: scores
    DB->>DB: 中位数聚合 + verdict 分类
```

---

## 三、What · 关键机制详解

<table>
<tr>
<th width="25%">机制</th>
<th width="35%">为什么需要</th>
<th width="40%">怎么实现</th>
</tr>
<tr>
<td><b>Cite-or-lose</b></td>
<td>LLM 会编造看似合理的引用</td>
<td>每条 evidence 必须 <code>{file, line_start, line_end, excerpt}</code>，归一化后做 grep 锚点匹配；失败标 <code>verified=False</code> + 失败原因</td>
</tr>
<tr>
<td><b>简繁双向匹配</b></td>
<td>中文语料常简繁混杂</td>
<td><code>zhconv</code> 在 search 时自动展开变体（"管控" ↔ "管控"），verify 时归一化为简体后比对</td>
</tr>
<tr>
<td><b>匿名盲审</b></td>
<td>位置偏见 / 标签偏见 / 风格偏见</td>
<td>SCORING 阶段把 PRO/CON 随机映射为 Side_A/Side_B，judge 看到的是去标签后的论据</td>
</tr>
<tr>
<td><b>三档 verdict</b></td>
<td>避免把 0.02 分差读成"真理"</td>
<td>按均分差距阈值分类：<code>RESOLVED</code>(≥1.5) / <code>CONTESTED_BUT_LEANING</code>(0.5–1.5) / <code>UNRESOLVED</code>(&lt;0.5)</td>
</tr>
<tr>
<td><b>主动声明 vulnerability</b></td>
<td>agent 倾向于隐藏弱点装强势</td>
<td>每条 claim 必须填 <code>vulnerability</code>，judge 在 <code>robustness</code> 维度按"主动声明真实弱点"打分；诚实加分</td>
</tr>
<tr>
<td><b>turn 预算 + 熔断</b></td>
<td>SDK 抛 max_turns 异常吞内容</td>
<td>异常路径仍保留 <code>capture.value</code>；prompt 强制告知"第 50 turn 之前必须 submit"</td>
</tr>
<tr>
<td><b>Resume cache</b></td>
<td>2 小时辩论中途崩溃损失大</td>
<td>每个 agent submit 后立即 dump <code>cache/&lt;actor&gt;.json</code>；<code>--resume &lt;run_id&gt;</code> 自动跳过已完成阶段</td>
</tr>
<tr>
<td><b>订阅限额自动重试</b></td>
<td>Claude Code 5 小时窗口耗尽时整个 run 会崩，10 小时长跑无人值守</td>
<td>识别 SDK 异常文本（rate limit / 5-hour / 429 等关键词）→ <code>RateLimitError</code> 抛到 <code>run_agent</code> → sleep 10 分钟自动重试，最多 60 次（10 小时容错）。期间事件流写 <code>rate_limit_hit</code></td>
</tr>
<tr>
<td><b>立场标签反转</b></td>
<td>同一语料库在不同议题中可能是不同方的弹药</td>
<td>prompt 显式提醒 agent："先看议题方向，再决定从哪类语料库取材"</td>
</tr>
<tr>
<td><b>WebSearch（可选）</b></td>
<td>本地语料库不够时补充事实</td>
<td><code>protocol.enable_web_for_lead</code> 开关；<code>source_class=WEB</code> 时跳过 grep，URL 作为 file_id</td>
</tr>
</table>

---

## 四、技术栈

```
┌──────────────────────────────────────────────────────────┐
│  应用层      orchestrator.py + report.py                  │
├──────────────────────────────────────────────────────────┤
│  agent 层    Claude Agent SDK (Python)                    │
│              ├── ClaudeAgentOptions                       │
│              ├── @tool / create_sdk_mcp_server (in-proc)  │
│              └── 用 Claude Code 登录态，无需 API key       │
├──────────────────────────────────────────────────────────┤
│  存储层      JSONL events  +  SQLite claims.db  +  MD     │
├──────────────────────────────────────────────────────────┤
│  校验层      verify.py: 简繁规范化 + grep 锚点匹配         │
├──────────────────────────────────────────────────────────┤
│  数据层      Pydantic models + zhconv 简繁转换            │
└──────────────────────────────────────────────────────────┘
```

### 核心依赖

| 包 | 版本 | 用途 |
|----|------|------|
| `claude-agent-sdk` | ≥ 0.97 | Agent runtime（替代 anthropic SDK，走 Claude Code 订阅） |
| `pydantic` | ≥ 2.5 | 数据模型与校验 |
| `pyyaml` | ≥ 6.0 | 议题与配置 |
| `python-dotenv` | ≥ 1.0 | （历史遗留，不再必需） |
| `zhconv` | ≥ 1.4 | 简繁双向匹配（关键） |

### 模型分工（默认配置）

| 角色 | 模型 | 理由 |
|------|------|------|
| Pro/Con Lead | `sonnet` | 检索+论证密集，性价比 |
| Judge (Conflict + Score) | `opus` | 评判质量优先 |
| Researcher (Phase 2) | `sonnet` 或 `haiku` | 文档分片检索可降级 |

---

## 五、安装与运行

### 前置条件

```bash
# 1. 安装并登录 Claude Code（订阅账号）
npm i -g @anthropic-ai/claude-code
claude login

# 2. Python 3.10+
python3 --version
```

### 安装

```bash
git clone https://github.com/we1005/truth-crucible.git
cd truth-crucible
pip install -r requirements.txt
```

### 运行（开箱即跑的 demo 议题）

```bash
# 默认议题：美国是否应该禁枪？（启用 WebSearch + 自带种子语料库）
python main.py

# 限制轮数（开发/调试）
python main.py --rounds 1

# 仅校验语料库与 CLI，不发起对话
python main.py --dry-run

# 续跑某次崩溃的 run（cache 命中部分自动跳过）
python main.py --resume 20260430-120000-abc123

# 仅跑议题中性化诊断（不进入辩论），写 runs/<id>/topic_diagnosis.md
python main.py --diagnose-topic
```

### 可视化（Phase 3）

```bash
# 1. 论据攻防图谱（用 Gephi / yEd 打开）
python scripts/export_argument_graph.py <run_id>

# 2. Web UI dashboard（只读浏览历史 run + 实时 SSE）
pip install fastapi 'uvicorn[standard]' sse-starlette
cd webui/frontend && npm install && npm run build && cd ../..
python -m webui.backend --serve-static    # 一进程：http://127.0.0.1:8000
# 或 dev 模式：python -m webui.backend --reload + cd webui/frontend && npm run dev
```

### 一次实跑成本参考

| 配置 | 耗时 | 总 token | 成本（订阅扣额度） |
|------|------|----------|--------------------|
| Demo 1 轮 / 3 论据/方 | ~10 min | ~80 K | ~$1–3 |
| 完整 4 轮 / 5 论据/方 / web 启用 | ~120 min | ~400 K | ~$15 |

---

## 六、输出物（每次 run）

```
runs/<run_id>/
├── events.jsonl              # 事件流（append-only，可重放可审计）
├── claims.db                 # SQLite：claims / evidence / conflicts / scores
├── conflicts.md              # 冲突点矩阵（人读）
├── rounds/
│   └── round_<k>.md          # 每轮记录
├── cache/
│   ├── pro_lead.json         # 各 agent submit 的原始 payload
│   ├── con_lead.json         # 用于 --resume
│   └── ...
├── final_report.md           # 最终报告：verdict + 评分 + 局限性声明
├── full_transcript.md        # （可选导出）完整辩论纪要
├── argument_graph.graphml    # （可选导出）论据攻防图谱（Gephi/yEd）
└── argument_graph.json       # （可选导出）同上 JSON 版（Web UI/调试）
```

### 导出论据攻防图谱

```bash
python scripts/export_argument_graph.py <run_id>
```

输出 `argument_graph.graphml` + `argument_graph.json`：
- 节点 = `claim` + `conflict` 两类
- 边 = `attacks`（claim→claim，来自论据回应链）+ `participates_in`（claim→conflict）
- claim 节点附 `weighted_total` 与六维分数（多 judge 取中位数），可用 yEd 按分数着色/调节大小

### 一条论据在 SQLite 中的样子

```sql
-- claims 表
INSERT INTO claims (id, side, round, text, vulnerability, confidence, data) VALUES
  ('C-PRO-R0-01', 'PRO', 0,
   'Universal background checks have moderate evidence of suicide-rate reduction...',
   '依赖于研究方法学，效应量在不同 meta-analysis 间差异较大...',
   0.75,
   '{"logic_chain": [...], "targets": [], ...}');

-- evidence 表（必须通过 grep 校验）
INSERT INTO evidence (claim_id, ord, file_id, line_start, line_end, excerpt, verified) VALUES
  ('C-PRO-R0-01', 0, 'PRO/seed_public_health.md', 32, 38,
   'RAND Corporation 2018 年综述发现...', 1);  -- ✅ verified

-- scores 表
INSERT INTO scores (claim_id, judge_id, weighted_total, data) VALUES
  ('C-PRO-R0-01', 'judge_score', 3.85,
   '{"factuality": {"value": 4.0, "comment": "..."}, ...}');
```

---

## 七、自带 Demo 议题

公开仓库自带一个**完整可跑的 demo**：

> **美国是否应该实行严格的枪支管控？**

包括：
- `config/topic.yaml` — 议题定义（PRO 主张 / CON 主张 / 背景）
- `examples/sample_corpus/PRO/seed_public_health.md` — 公共卫生与比较国际证据
- `examples/sample_corpus/CON/seed_constitutional.md` — 第二修正案与持枪权
- `examples/sample_corpus/CRITICAL_OF_BOTH/seed_pragmatic_critique.md` — 对双方话语策略的批判
- 启用 WebSearch 自动补充 CDC / FBI / Heller 案等公开来源

> **真相熔炉的特色**不在于"判谁赢"，而在于把双方最强的 N 条论据 + 它们各自的 evidence 链 + 6 维度的相对优劣，**结构化地暴露给读者自己去权衡**。当系统说 UNRESOLVED 时，它在告诉你：在这个语料库 + 这个评分框架下，这真的是个未决议题，请别让任何一方的话术骗你。

---

## 八、用你自己的议题与语料库

把你想辩论的议题做成新的 yaml：

```yaml
# config/my_topic.yaml
topic:
  question: "..."
  pro_position: "..."
  con_position: "..."
  context: "..."

corpus:
  root: "path/to/your/corpus"
  classes:
    PRO:    { dir: "supportive_books" }
    CON:    { dir: "opposing_books" }
    CRITICAL_OF_BOTH: { dir: "third_perspective" }
  analysis_suffix: "_analysis.md"
```

并运行：

```bash
python main.py --topic config/my_topic.yaml
```

### 立场标签的反转性

同一语料库在不同议题中扮演的角色完全不同。例如一本支持某项运动的书，在 "运动是否成功" 议题里是正方弹药，但在 "运动是否被外部影响" 议题里可能成为反方弹药。**Truth Crucible 通过 prompt 显式告知 agent 这一点，而非硬编码语料-立场对应关系**。

---

## 九、设计原则（非协商）

1. **不解决学术争议** — 给的是评分，不是真理
2. **不替用户思考** — 报告里强制包含「局限性声明」
3. **不静默失败** — 异常都会进 `events.jsonl`；`agent_error` / `no_submit` / `verify_failure_reason` 全有结构化记录
4. **不锁死供应商** — agent 层薄薄一层抽象（`run_agent()`），未来要切 OpenAI/Gemini 只改 200 行
5. **不做花架子** — 没用 LangChain / CrewAI / AutoGen 等抽象层；自己写薄薄的协议层，全部代码 ~2000 行可全读

---

## 十、Phase 路线

<details>
<summary><b>Phase 1 — MVP 单 judge 单 lead（已稳定）</b></summary>

- ✅ Pro/Con Lead × 1 + Judge × 1
- ✅ 状态机 + cite-or-lose + 简繁双向 + resume cache
- ✅ 三档 verdict + 6 维评分
- ✅ 异常路径保留 capture（max_turns 抛异常仍能挽救）
- ✅ 订阅限额自动重试（10 小时容错窗口）
</details>

<details open>
<summary><b>Phase 2 — 多裁判 + 子 agent 集群（已实现）</b></summary>

- ✅ 每方 N 个 Researcher subagent（按文档分类分片，ThreadPoolExecutor 并行）
- ✅ N 个 Judge 独立匿名打分 → 中位数聚合
- ✅ Meta-Judge 审一致性 + 单次定向 rescore
- ✅ 强制 steelman 协议（K≥2 时先用最强方式复述对方观点）
- ✅ 谄媚检测 + 位置交换重做（连续 2 轮趋同触发立场互换）
- ✅ Cache schema_version：旧 cache 自动失效，避免污染

启用：在 `config/topic.yaml` 里设 `researcher_count_per_side` /
`scoring.judge_count` / `scoring.enable_meta_judge` / `protocol.enable_steelman` /
`protocol.enable_position_swap`。未设置走 Phase 1 行为（向后兼容）。
</details>

<details open>
<summary><b>Phase 3 — 议题中性化 + 图谱 + Web UI（已实现）</b></summary>

- ✅ **议题中性化预处理 agent**（6 维偏向检测 → 诊断报告 / 可选改写；下游 prompt 用中性版，原议题在 events.jsonl 留底）。开关：`protocol.topic_neutralization: off|diagnose|rewrite`，CLI `--diagnose-topic` 单独跑诊断
- ✅ **论据攻防关系图谱**（claim + conflict 节点 / attacks + participates_in 边）。导出：`python scripts/export_argument_graph.py <run_id>` → `argument_graph.{graphml,json}`
- ✅ **Web UI dashboard**（FastAPI + React + Vite）：runs 列表 + 6 tab（events SSE / claims / conflicts / scores 热图 / react-flow 图谱 / final_report）。复用 `src/graph.py`，schema 不漂移
- ⏭ 跨模型 cross-check（Gemini / GPT-4 judge）打破共享偏见 — 因外部 API 费用暂跳过
</details>

---

## 十一、目录结构

```
truth-crucible/
├── README.md                    ← 你正在看
├── pyproject.toml               ← 包元信息
├── requirements.txt             ← 核心 5 + Web UI 3 个依赖
├── main.py                      ← CLI 入口
│
├── config/
│   └── topic.yaml               ← 默认 demo 议题（美国禁枪）
│
├── examples/
│   └── sample_corpus/           ← demo 议题的种子语料库
│       ├── PRO/
│       ├── CON/
│       └── CRITICAL_OF_BOTH/
│
├── prompts/
│   ├── pro_lead.md              ← 正方系统提示
│   ├── con_lead.md              ← 反方系统提示
│   ├── judge_conflict.md        ← 裁判：抽冲突点
│   ├── judge_score.md           ← 裁判：盲审打分
│   └── topic_neutralizer.md     ← Phase 3：议题措辞 6 维偏向检测
│
├── src/
│   ├── models.py                ← Pydantic：Claim/Evidence/Score/Verdict
│   ├── config.py                ← YAML 加载
│   ├── corpus.py                ← 索引 + 简繁双向 search
│   ├── storage.py               ← JSONL + SQLite 持久化
│   ├── verify.py                ← cite-or-lose grep 校验
│   ├── agents.py                ← Claude Agent SDK 集成 + MCP tools
│   ├── orchestrator.py          ← 状态机主循环
│   ├── sycophancy.py            ← Phase 2：谄媚检测 + 位置交换
│   ├── topic_neutralizer.py     ← Phase 3：议题中性化预处理
│   ├── graph.py                 ← Phase 3：论据攻防图谱构造（CLI + Web UI 共享）
│   └── report.py                ← Markdown 报告生成
│
├── scripts/
│   ├── export_full_transcript.py ← 从 SQLite 导出完整辩论纪要
│   └── export_argument_graph.py  ← 导出论据攻防图谱（GraphML + JSON）
│
├── webui/                          ← Phase 3：只读 dashboard
│   ├── README.md                   ← API 路由 / 启动说明
│   ├── backend/                    ← FastAPI + SSE
│   │   ├── app.py / __main__.py
│   │   ├── security.py             ← run_id 正则 + 文件白名单
│   │   ├── routes/                 ← runs.py + stream.py (SSE)
│   │   └── services/               ← run_index / run_reader / graph_service
│   └── frontend/                   ← React + Vite + react-flow
│       ├── package.json / vite.config.ts
│       └── src/                    ← pages + components (events / claims /
│                                       conflicts / scores / graph / report)
│
└── runs/                        ← 每次 run 一个目录（gitignore）
    └── <timestamp>-<hash>/
        ├── events.jsonl
        ├── claims.db
        ├── cache/
        ├── rounds/
        ├── conflicts.md
        ├── final_report.md
        └── full_transcript.md   （脚本生成）
```

---

## 十二、致谢与参考

本项目设计参考了：

- [Du et al., ICML 2024 — Improving Factuality and Reasoning through Multiagent Debate](https://arxiv.org/abs/2305.14325)
- [Liang et al., 2023 — Encouraging Divergent Thinking through MAD（DoT 问题）](https://arxiv.org/abs/2305.19118)
- [Irving & Christiano, 2018 — AI Safety via Debate](https://arxiv.org/abs/1805.00899)
- [Anthropic — Building Agents with the Claude Agent SDK](https://www.anthropic.com/engineering/building-agents-with-the-claude-agent-sdk)
- [PROClaim — Courtroom-Style Multi-Agent Debate](https://arxiv.org/html/2603.28488v1) — 法庭式角色拆分启发
- [Geoffrey Huntley — Ralph technique](https://github.com/frankbria/ralph-claude-code) — 单 agent 长循环编排（本项目借鉴熔断 / 退出检测）

---

## 十三、License

MIT License — 详见 LICENSE 文件。

---

<div align="center">

**Truth Crucible v0.1 · Phase 1 MVP**

*把争议性议题烧进熔炉，看真相能否经得起对抗。*

</div>
