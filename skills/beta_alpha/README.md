# beta_alpha — 产业链Beta / 个股Alpha 模块

种子链模板、量化分析、Skill 编排、LLM 草稿生成都在本包内；
平台其余部分（api / harness / 研报钩子）只使用下面「对外入口」表里的名字。

## 结构

```
beta_alpha/
├── chains/               种子链模板 (*.yaml, 专业知识载体, 可手编扩展; 规范见 _template.yaml)
├── analysis/             原子能力层 (纯 SQL+pandas, 无 LLM)
│   ├── chain_analysis.py   环节->标的三源映射 + 环节指数/超额收益
│   └── chain_extract.py    研报正文 -> fin.chain_extract 环节抽取
├── skills/               Skill 编排层 (LLM 解析与综述)
│   ├── beta.py             BetaSkill (链解析->映射->综述)
│   └── alpha.py            AlphaSkill (预期差四象限)
├── forge.py              LLM 生成种子链草稿、结构校验、关键词命中率复查、保存
├── prompts.py            全部提示词 (JSON 花括号 {{}} 转义)
    单测位于项目根目录的 tests/skills/beta_alpha/
```

## 对外入口（平台接线点只认这些）

| 入口 | 消费方 |
|---|---|
| `beta_alpha.skills.beta.BetaSkill` / `alpha.AlphaSkill` | `harness/mcp/tools/chain_alpha.py`；CLI `python -m skills.beta_alpha.skills.beta\|alpha` |
| `beta_alpha.analysis.chain_analysis` CLI | 量化速览 `python -m skills.beta_alpha.analysis.chain_analysis ai_compute` |
| `beta_alpha.analysis.chain_extract.spawn_chain_extract` | 研报深度提取后的闲时任务 |
| `beta_alpha.forge.forge_chain` / `save_chain_yaml` | `api/chains_api.py`（生成草稿的 SSE、保存；保存仅管理员） |

## 验证

```bash
pytest tests/skills/beta_alpha                                  # 结构与规则
python -m skills.beta_alpha.analysis.chain_analysis ai_compute   # 改链模板后必跑
python -m skills.beta_alpha.skills.beta "AI算力产业链有哪些环节"  # 端到端(含LLM)
python -m skills.beta_alpha.skills.alpha "中际旭创的预期差"
```

## 约定

- 分层契约不变：`skills/base.py` 的 `SkillContext`、`harness/llm.py` 工厂、`storage/pg.py` 由平台提供，本包不反向定义
- 改分档阈值/单位归一/趋势判定：改纯函数（`assign_tier`/`to_yuan`/`classify_drift`）并补 tests
- 新增产业链：在 `chains/` 加 YAML，字段规范见 `chains/_template.yaml`
- 详细设计：`docs/agents/chain_beta_skill.md`（历史设计稿，路径以本 README 为准）
