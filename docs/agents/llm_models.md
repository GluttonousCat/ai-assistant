# LLM 模型体系设计

> Alpha Finance Radar 平台 · 模型路由与用途体系
> 更新：2026-11-20

## 一、系统设计

### 1.1 模型约定（现行）

| 类别 | 模型 | 说明 |
|------|------|------|
| **文本模型（统一）** | `deepseek-v4.1-flash-1017` | 思考型模型，**开启最强思考**（`llm.enable_thinking: true`，2026-09-03 起全局默认）；开思考必须配足 `llm.max_tokens`（32768，思考与正文共用预算） |
| **多模态模型（统一）** | `qwen3.8-omni-flash` | 视觉输入（图片型 PDF OCR / 图片理解）。视觉用途单独配置；用途级 `enable_thinking: false`（OCR 逐页高频，关思考省时省钱） |
| embedding（预留） | `text-embedding-v3` | 向量化（未来研报 RAG） |

网关：`https://dashscope.aliyuncs.com/compatible-mode/v1`（阿里云百炼，OpenAI 兼容协议，key 在 `.env OPENAI_API_KEY`）。

### 1.2 思考开关体系（2026-09-03）

思考参数由 **`harness/llm.py LLMClient._default_kwargs()` 统一注入**，业务代码一律不传：

```
思考开关: 显式 kwargs > llm.models.<用途>.enable_thinking > llm.enable_thinking(全局) > True
输出预算: 显式 kwargs > llm.models.<用途>.max_tokens > llm.max_tokens(全局, 思考与正文共用预算)
```

- 小预算只能与关思考同时配置：思考模型会先把预算花在推理上，正文为空（见历史表 2026-09-03 一条）。
  当前只有 `nl2sql` 这么做（关思考 + 4096，只出一条 SELECT）；
- 流式 `stream()` 自动跳过思考块（`reasoning_content`），只产出正文 delta；两种流式调用都带
  `stream_options.include_usage`，用量在流结束时计量（不带的话供应商不回 usage，token 记成 0）；
- `analysis` 用途（文件名→机构/标的/行业/地区）2026-11-30 起同样走 LLMClient（`get_analysis_llm()`），
  不再有绕过统一注入的直连调用；
- **开思考的代价**：单篇深度提取 ~10s → ~90s，元数据分析 ~2s → ~15s。若某用途嫌慢，
  config 该用途加 `enable_thinking: false` 即可，无需改代码。

### 1.3 用途路由（purpose 体系）

模型选择按「用途」解耦，代码不感知具体模型名，配置见 `config.yaml llm.models`：

```yaml
llm:
  enable_thinking: true          # Default for text models.
  max_tokens: 32768              # Shared reasoning and output budget.
  models:
    default:   {model: deepseek-v4.1-flash-1017}
    agent:     {model: deepseek-v4.1-flash-1017}
    extract:   {model: deepseek-v4.1-flash-1017}
    analysis:  {model: deepseek-v4.1-flash-1017}
    nl2sql:    {model: deepseek-v4.1-flash-1017, enable_thinking: false, max_tokens: 4096}
    vision:    {model: qwen3.8-omni-flash, enable_thinking: false}
    embedding: {model: text-embedding-v3}
```

| 用途 | 场景 | 工厂函数 |
|------|------|---------|
| `default` | 兜底，未指定用途的一切 | `LLMClient()` 直构 |
| `agent` | 意图识别 L2、SQL 生成/解读、研报综合解读、扫描件解读 | `get_agent_llm()` |
| `extract` | 研报长文本结构化 JSON 提取 | `get_extract_llm()` |
| `analysis` | 文件名→机构/标的/行业/地区（LLM Analysis） | `get_analysis_llm()` |
| `nl2sql` | 自然语言转 SQL 快速路径 | `get_nl2sql_llm()` |
| `vision` | 图片型 PDF 逐页 OCR、图片理解 | `get_vision_llm()` |

**换模型只改 config.yaml 一处**。每个用途还可单独覆盖 `api_key`/`base_url`（不同厂商混布，如 agent 用 Claude、extract 用 deepseek）：
- 配置项 `llm.models.<用途>.api_key / base_url`
- 或环境变量 `LLM_<用途>_API_KEY / LLM_<用途>_BASE_URL`

### 1.3 实现链路

```
调用方 (skill / api / tool)
   │ get_agent_llm() / get_vision_llm() ...
   ▼
harness/llm.py LLMClient(purpose=...)
   │ core/config.py llm_model_for(purpose)   ← 用途→模型名
   │ core/config.py llm_model_override(purpose) ← 用途→key/base_url 覆盖
   ▼
OpenAI SDK (dashscope compatible-mode)
```

## 二、历史问题与处理记录

| 问题 | 根因 | 处理方案 | 状态 |
|------|------|---------|------|
| `.env` 设为 `-1017` 后，百炼仍收到旧模型调用 | 用途级模型配置优先用于已命名用途，在线实例也从独立发布目录读取配置 | 同步文本、视觉的用途配置和发布目录，重启在线服务 | 2026-11-20 已验证文本及读图调用 |
| deepseek-v4-flash 视觉调用返回"我没有收到图片" | 该模型在 dashscope 网关不接收图片输入（三种消息格式实测均失败） | 视觉用途独立路由到 qwen 多模态（purpose 体系由此建立） | ✅ 已修复 |
| deepseek 提取整批"解析失败"、content 为空 | 思考模型默认开思考，`max_tokens=200` 被思考过程耗尽，`finish_reason=length` | 当时方案=全局关思考；**2026-09-03 反转**：开最强思考 + `llm.max_tokens=16384` + client 统一注入（根因本就是预算太小，不是思考本身） | ✅ 已修复 (2026-09-03 重新定性) |
| qwen-flash 小模型元数据提取质量差（标的硬凑） | 模型能力 + prompt 规则弱 | 换回 deepseek-v4-flash + 规范化 prompt（词表约束），见 frontend/reports.md | ✅ 已修复 |
| 模型名散落各处硬编码 | 初版直接写死 | purpose 路由体系（本档 1.3），代码零模型名 | ✅ 本轮 |
| 英文原版研报提取出英文 core_view/key_points | prompt 未约束输出语言 | REPORT_EXTRACT_PROMPT / META prompt 显式「所有文本字段一律简体中文，英文必须翻译」 | ✅ 已修复 (2026-09-03) |
| 用途级 `max_tokens` 不生效（config 里 nl2sql 的 4096 是死键，实际按 32768 发） | `_default_kwargs()` 只读全局 `llm.max_tokens` | 先读 `llm.models.<用途>.max_tokens`，再退回全局 | ✅ 已修复 (2026-11-30) |
| 流式文本调用的 token 用量记成 0（研报抽取是用量大头） | `stream()` 没带 `stream_options.include_usage`，供应商不回 usage | 与 `stream_with_tools` 一致，默认带上 | ✅ 已修复 (2026-11-30) |
| 文件名元数据分析直连 SDK、自带 `_thinking_kwargs()` | 绕过 LLMClient 的统一注入，用途配置改了它不跟 | 改走 `get_analysis_llm()` | ✅ 已修复 (2026-11-30) |

## 三、调用规范（新代码必读）

1. **不要在业务代码里写模型名**——用 `get_*_llm()` 工厂，用途路由自动解析
2. **不要在业务代码里传 `enable_thinking`/`max_tokens`**——LLMClient 按 config 统一注入
   （优先级见 1.2）；调用途嫌慢/要静音在 config 里按用途覆盖
3. 新增用途：config.yaml 加 `llm.models.<新用途>` + `harness/llm.py` 加工厂函数，两处各一行
4. 视觉调用成本敏感（每页一次）：单册页数上限护栏（默认 10 页）
5. 面向用户的输出（提取结果/解读）：prompt 里显式要求简体中文


### 2026-11-12 历史问题与处理记录补充

| 根因 | 处理方案 | 验证 |
|---|---|---|
| 用途级 api_key/base_url 优先取 YAML，违背 env > YAML | 恢复环境变量优先，支持仅环境变量覆盖 | 配置读取检查与全目录回归通过 |

模型工厂示例 max_tokens 与项目约定统一为 32768。
