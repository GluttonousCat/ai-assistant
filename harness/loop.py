# -*- encoding: utf-8 -*-
"""
Agent conversation loop (core of the new conversation entry point).

Paradigm: LLM autonomous decision + MCP tool loop (replaces the old intent-routing + fixed pipelines)
  user -> [system(caliber knowledge + rules) + session history + user]
       -> LLM (deepseek, function-calling, 30 read-only tools)
       -> tool execution (thread + timeout) -> result fed back -> decide again ... -> final Chinese answer

Sandbox policy (read-only safety):
- Only read_only=True tools are exposed (30; write tools like forge_chain never enter the conversation)
- Per-tool timeout (default 120s, OCR 600s); on timeout an error is returned to the LLM instead of waiting
- Cap on LLM decision rounds (MAX_ROUNDS); repeated calls of the same tool+args guard against infinite loops
- Tool results are truncated before injection into the LLM (MAX_RESULT_CHARS); tools themselves cap row counts (df_payload)

Event protocol (SSE, isomorphic with the old chain so the frontend works unchanged):
  stage     {stage:"tool", message:"调用 query_financials …"}   tool execution progress
  tool_call {tool, args, ok, elapsed_ms, rows}                   tool result metadata (new)
  data      {intent:"agent", tool, data, columns, rows}          tabular result (chart rendering)
  delta     {text, replace?}                                     answer chunks, streamed as the model writes
             replace: this chunk starts the answer over, dropping text a round streamed
             before it went on to call tools (narration, not the answer)
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from core.logger import get_logger
from core.config import get_config
from core import metrics
from harness import session, trajectory
from harness.execution import TOOL_TIMEOUTS, DEFAULT_TOOL_TIMEOUT, run_tool as _run_tool, execute_batch, model_tool_result
from harness.prompts import build_system_prompt

logger = get_logger(__name__)

SseFormatter = Callable[[str, object], str]

# ---------- Sandbox parameters (defaults; overridable via config.yaml agent.sandbox, effective after restart) ----------
_sb = get_config()
FAST_LANE_ENABLED = bool(_sb.get("agent.fast_lane.enabled", True))   # fast-lane master switch (config)
MAX_ROUNDS = int(_sb.get("agent.sandbox.max_rounds", 8))
MAX_RESULT_CHARS = int(_sb.get("agent.sandbox.max_result_chars", 4000))
REPEAT_LIMIT = int(_sb.get("agent.sandbox.repeat_limit", 3))          # max calls of the same (tool, args)
MAX_SAME_TOOL_CALLS = int(_sb.get("agent.sandbox.max_same_tool_calls", 4))   # per-tool-name cap, prevents grinding segment by segment
MAX_REPORT_BATCH_SIZE = int(_sb.get("agent.sandbox.max_report_batch_size", 12))


# ---------- System prompt (professional know-how lives here) ----------


def _extract_table(data: Any) -> Optional[Dict[str, Any]]:
    """Extract a table from a tool result."""
    if not isinstance(data, dict):
        return None
    for holder in (data, data.get("table")):
        if isinstance(holder, dict) and isinstance(holder.get("data"), list) \
                and isinstance(holder.get("columns"), list) and holder["data"]:
            return {"columns": holder["columns"], "data": holder["data"],
                    "rows": holder.get("rows", len(holder["data"]))}
    return None


def _fmt_tool_args(args: Dict[str, Any]) -> str:
    """Args -> short summary (shared by the stage bubbles and history records)."""
    parts = []
    for k, v in (args or {}).items():
        if v in (None, "", []):
            continue
        s = str(v)
        parts.append(f"{k}={s[:20]}{'…' if len(s) > 20 else ''}")
    return ", ".join(parts)[:90]


STREAM_BURST_S = 0.08   # streamed text is merged into bursts of this length (one SSE frame per burst)


def _delta(sse: SseFormatter, holder: Dict[str, Any], text: str) -> str:
    """Answer text; a pending reset turns the chunk into a `replace` (see the protocol above)."""
    data = {"text": text}
    if holder.pop("reset", None):
        data["replace"] = True
    return sse("delta", data)


async def _streamed(call: Callable[[Callable[[str], None]], Any]) -> AsyncIterator[Any]:
    """Run one streaming model call in a thread: yields merged text bursts, then the finished message."""
    loop, pending = asyncio.get_running_loop(), asyncio.Queue()

    def on_text(text: str) -> None:
        loop.call_soon_threadsafe(pending.put_nowait, text)

    task = asyncio.create_task(asyncio.to_thread(call, on_text))
    task.add_done_callback(lambda _: pending.put_nowait(None))
    while True:
        parts = [await pending.get()]
        deadline = loop.time() + STREAM_BURST_S
        while parts[-1] is not None:
            try:
                parts.append(await asyncio.wait_for(pending.get(), max(0, deadline - loop.time())))
            except asyncio.TimeoutError:
                break
        text = "".join(part for part in parts if part)
        if text:
            yield text
        if parts[-1] is None:
            yield task.result()
            return


async def _execute_batch(calls: List[tuple]) -> List[Dict[str, Any]]:
    # Compatibility seam also preserves tests/clients overriding loop._run_tool.
    return await execute_batch(calls, runner=_run_tool)


# ============================================================
# Fast lane: high-confidence simple query/compare goes straight to FinQuerySkill (saves 1-2 LLM decision rounds)
# ============================================================

FAST_PATH_CONFIDENCE = 0.85   # only core-keyword hits (0.9/0.95) qualify; better to miss the fast lane than take it wrongly
NL2SQL_TIMEOUT = 30           # fast-lane LLM SQL generation timeout (seconds); on timeout fall back to the rule engine

# Deep-water words: any occurrence abandons the fast lane — these words imply compound intents /
# extended domains / analysis needs, where the fast lane would answer only half
# (e.g. "最新市盈率和估值分位一起看看" once returned only the wide quotes table)
_DEEP_WORDS = ("分钟", "60F", "60f", "30F", "30f", "15F", "15f", "小时线", "分析", "怎么看", "怎么样", "为什么", "一起", "同时", "还有", "再看看",
               "对比分析", "分位", "水位", "预期差", "分歧", "研报", "风险", "排雷",
               "产业链", "环节", "受益", "形态", "扫描", "预测", "兑现", "财报体检")


def _fast_path_intent(text: str) -> Optional[str]:
    """Pure L1 rule verdict (no LLM call): returns 'query'/'compare' for the fast lane, None for the Agent loop.

    Triple gate (prefer missing over mis-hitting — a wrong fast-lane hit would hijack a
    compound/common-sense question and answer only half of it):
    (1) L1 hits query/compare with confidence >= 0.85 (core keyword / composite signal);
    (2) text contains a stock entity (dictionary / 6-digit code) — a data query must have a
      target; questions without an A-share entity like "什么是市盈率"/"特斯拉的营收" go to the Agent loop;
    (3) no deep-water words (_DEEP_WORDS) — compound intents / extended domains go to the
      Agent loop for a complete answer.
    """
    try:
        if any(w in text for w in _DEEP_WORDS):
            return None
        from harness.intent import get_intent_classifier
        clf = get_intent_classifier()
        r = clf._rule_classify(text)          # L1 only, millisecond-level
        if r.intent not in ("query", "compare") or r.confidence < FAST_PATH_CONFIDENCE:
            return None
        from tools.finance.stock_kb import get_stock_kb
        if not get_stock_kb().match_stock(text):
            return None
        return r.intent
    except Exception as e:  # noqa: BLE001 fast-lane failure must not affect the main path
        logger.debug(f"快车道判定异常: {e}")
    return None


# ============================================================
# Fast-lane NL2SQL: LLM generation (more robust for complex time/metric phrasing), rule engine as fallback
# ============================================================

def _extract_sql(text: str) -> Optional[str]:
    """Extract SQL from LLM output (strip ```sql fences, take the first SELECT/WITH statement)."""
    import re
    if not text:
        return None
    t = text.strip()
    m = re.search(r"```(?:sql)?\s*(.+?)```", t, re.DOTALL | re.IGNORECASE)
    if m:
        t = m.group(1).strip()
    m = re.search(r"((?:SELECT|WITH)\b.+?;?)$", t,
                  re.DOTALL | re.IGNORECASE)
    if not m:
        return None
    sql = m.group(1).strip().rstrip(";")
    return sql if sql.upper().startswith(("SELECT", "WITH")) else None


def _alias_digest(limit: int = 34) -> str:
    """Metric Chinese-alias -> field mapping digest (goes into the prompt; length-capped)."""
    try:
        from tools.finance.metrics import QUERY_METRICS
        items = list(QUERY_METRICS.items())[:limit]
        return "; ".join(f"{k}={v['field']}" for k, v in items)
    except Exception:  # noqa: BLE001
        return ""


def _llm_nl2sql(text: str, context_stocks=None) -> Optional[str]:
    """LLM generates a read-only SELECT (synchronous; wrapped in to_thread by callers).

    The rule engine generates no filter for relative times like '最近三年' (recent_years
    falls into an empty branch), distorting the time span — LLM generation is more robust
    for time/metric/compound conditions; the rule engine is only a fallback.
    """
    from harness.llm import get_nl2sql_llm
    from harness.mcp.tools._common import resolve_stocks
    from tools.finance.sql_guard import validate_sql

    # Entity resolution happens in the rule layer (milliseconds); the LLM only assembles SQL — zero entity hallucination
    entities = resolve_stocks(text) or []
    if context_stocks and not entities:
        entities = [{"ts_code": c, "name": n} for c, n in context_stocks]
    ent_desc = "; ".join(f"{e['name']}(ts_code='{e['ts_code']}')" for e in entities) \
        or "无 (全市场/行业查询)"

    prompt = f"""你是 PostgreSQL 只读查询生成器。把用户问题转成**一条** SELECT 语句。

可用表 (只允许 stock/fin 两个 schema, 只读):
- 财务四表联查 (报告期口径): FROM fin.income i JOIN stock.stock_basic s ON i.ts_code=s.ts_code
  LEFT JOIN fin.fina_indicator f ON i.ts_code=f.ts_code AND i.end_date=f.end_date AND i.report_type=f.report_type
  LEFT JOIN fin.balancesheet b ON (同上关联条件) LEFT JOIN fin.cashflow c ON (同上关联条件)
  WHERE i.report_type='1'
  常用字段: i.end_date 报告期, i.revenue 营业收入, i.n_income_attr_p 归母净利润,
  i.basic_eps, i.total_revenue; f.grossprofit_margin 毛利率, f.roe, f.or_yoy, f.netprofit_yoy,
  f.debt_to_assets; b.total_assets, b.goodwill; c.n_cashflow_act 经营现金流
- 行情估值: stock.daily d (trade_date, close, pct_chg) JOIN stock.daily_basic db
  (pe_ttm, pb, total_mv, turnover_rate) ON 同 trade_date+ts_code
- 行业: stock.v_industry_current (ts_code, industry_l1, industry_l2)
- 指标别名: {_alias_digest()}

规则:
1. 只输出 SQL 本身, 不要任何解释或围栏
2. 只读 SELECT; 必须带 LIMIT (时序 ≤48, 其他 ≤30)
3. 时间口径 (财报为累计口径):
   - "最近N年" = 最近 N 个**年报** (end_date 为 12-31 的行): 子查询按 end_date DESC
     取年报 LIMIT N, 输出 ORDER BY end_date ASC — 严禁无限定取 48 期混入季度;
     仅当用户明说"季度/报告期"才取全部报告期
   - "2024年报" = i.end_date = '2024-12-31'; "2024中报" = '2024-06-30';
     "2024" 无后缀 = 该年年报; 行情时间用 d.trade_date
   - 财报查询中的 "2023Q1"、"2023年1季报"、"2023年一季报" 均指 i.end_date = '2023-03-31'。
4. 股票实体一律用上面给出的 ts_code 等值过滤; 已解析实体: {ent_desc}
5. 时序查询 ORDER BY end_date ASC (旧→新, 便于图表); 非时序按数值 DESC
6. SELECT 列固定包含 s.name AS stock_name 与报告期 i.end_date
   (行情查询用 d.trade_date) — 即使单期查询也不要省略, 前端展示依赖;
   指标列可用中文别名 (如 i.revenue AS 营业收入)

用户问题: {text}"""
    try:
        resp = get_nl2sql_llm().invoke(prompt)
    except Exception as e:  # noqa: BLE001 LLM failure falls back to the rule engine
        logger.warning(f"快车道 LLM 生成 SQL 失败: {e}")
        return None
    sql = _extract_sql(resp)
    if sql and validate_sql(sql).valid:
        return sql
    logger.warning(f"快车道 LLM SQL 未过校验, 丢弃: {(sql or '')[:120]}")
    return None


async def _fast_query_stream(text: str, session_id: Optional[str],
                             sse: SseFormatter) -> AsyncIterator[str]:
    """Fast lane: LLM generates SQL (rule engine as fallback) -> validate -> execute -> chart + rule-based brief.

    A single LLM call (~4-10s) saves the Agent loop's tool-selection and answering rounds;
    the brief is still a zero-LLM rule summary; deeper interpretation is triggered by follow-ups entering the Agent loop.
    Same event protocol as the Agent loop; results go into session history so follow-ups continue seamlessly.
    """
    from harness.session import get_session_stocks, update_session_from_result
    from skills.fin_query.skill import FinQuerySkill, _result_brief
    from tools.finance.sql_guard import validate_sql, force_limit

    yield sse("stage", {"stage": "intent", "message": "意图识别: query (快车道)"})
    session.append_user(session_id, text)
    skill = FinQuerySkill()
    context_stocks = get_session_stocks(session_id)

    # 1. LLM generation (primary, 30s timeout), rule engine (fallback)
    yield sse("stage", {"stage": "sql", "message": "LLM 生成查询语句…"})
    sql = None
    try:
        sql = await asyncio.wait_for(
            asyncio.to_thread(_llm_nl2sql, text, context_stocks),
            timeout=NL2SQL_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning(f"快车道 LLM NL2SQL 超时 (>{NL2SQL_TIMEOUT}s), 走规则兜底")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"快车道 LLM NL2SQL 异常: {e}")
    if not sql:
        sql, _, _tables = await asyncio.to_thread(
            skill._generate_sql, text, context_stocks)
    if not sql:
        yield sse("delta", {"text": skill._friendly_parse_error(text)})
        return
    yield sse("stage", {"stage": "sql", "message": "SQL 已生成, 校验执行中…"})

    guard = validate_sql(sql)
    if not guard.valid:
        yield sse("delta", {"text": f"SQL 校验失败: {guard.error}"})
        return
    try:
        df, elapsed = await asyncio.to_thread(skill._execute_sql, force_limit(sql, 1000))
    except Exception as e:  # noqa: BLE001
        yield sse("delta", {"text": f"查询执行失败: {e}"})
        return

    records = df.to_dict("records")
    update_session_from_result(session_id, text, records)
    yield sse("stage", {"stage": "exec",
                        "message": f"查询返回 {len(df)} 行 ({elapsed:.1f}s)"})
    yield sse("data", {"intent": "query", "tool": "query_financials",
                       "data": records, "columns": list(df.columns),
                       "sql": sql, "rows": len(df)})

    if df is None or df.empty:
        answer = ("查询无结果。可能原因：该报告期无数据、股票代码不正确、或筛选条件过严。"
                  "换一种问法或直接问我怎么查。")
    else:
        answer = (_result_brief(df)
                  + "\n\n(数据已图示。要趋势解读、原因分析或对比, 继续追问即可)")
    yield sse("delta", {"text": answer})

    session.append_assistant(
        session_id, answer,
        [{"name": "query_financials", "args": {"直连": text[:40]},
          "ok": True, "elapsed_ms": int(elapsed * 1000), "rows": len(df)}])


async def _decision_loop(llm, tools, messages: List[Dict[str, Any]],
                         sse: SseFormatter, holder: Dict[str, Any],
                         max_rounds: int = MAX_ROUNDS) -> AsyncIterator[str]:
    """Shared decision loop (one mechanism for full-tools / domain subagent / escalated continuation).

    Emits SSE events; on exit writes to holder:
      final_text  final answer (content of the round with no tool calls)
      tool_events [{name, args, ok, elapsed_ms, rows}] (accumulated across calls)
      escalated   bool — the subagent called the escalate pseudo-tool, requesting full-tool takeover
    messages is appended in place (context already gathered is preserved across escalation).

    Sandbox: only tools listed in this round's manifest are executed (the model occasionally
    hallucinates tool names outside the manifest but present in the global registry — observed
    in practice; must be blocked at the execution layer and guided toward escalate).
    """
    from harness.subagent import ESCALATE_TOOL
    allowed = {t["function"]["name"] for t in tools}
    call_counts: Dict[str, int] = {}          # exact (tool, args) dedup
    name_counts: Dict[str, int] = {}          # report lookups count batches, other tools count calls
    holder.setdefault("tool_events", [])
    holder["final_text"] = ""
    holder["escalated"] = False

    async def ask(**call):
        """One model call: its text streams out as deltas, the finished message lands in holder["round"]."""
        streamed, message = 0, None
        async for piece in _streamed(lambda on_text: llm.stream_with_tools(messages, tools, on_text, **call)):
            if isinstance(piece, str):
                streamed += len(piece)
                yield _delta(sse, holder, piece)
            else:
                message = piece
        holder["round"] = (streamed, message)

    for round_no in range(1, max_rounds + 1):
        metrics.record("session_round", session_id=holder.get("session_id"),
                       round_no=round_no)
        async for frame in ask():
            yield frame
        streamed, message = holder.pop("round")
        tool_calls = getattr(message, "tool_calls", None)
        if not tool_calls:
            holder["final_text"] = (message.content or "").strip()
            holder["answer_streamed"] = streamed > 0
            return

        # The round went on to call tools, so anything it said first was narration, not the answer.
        holder["reset"] = streamed > 0

        # ---- Parse this round's calls (escalate pseudo-tool intercepted first) ----
        batch = []          # [(tc, fname, fargs, env_or_None)]  None=pending execution
        report_batch_counts: Dict[str, int] = {}
        for tc in tool_calls:
            fname = tc.function.name
            try:
                fargs = json.loads(tc.function.arguments or "{}")
                if not isinstance(fargs, dict):
                    fargs = {}
            except json.JSONDecodeError:
                fargs = {}

            if fname == ESCALATE_TOOL:
                reason = str(fargs.get("reason", ""))[:100]
                holder["escalated"] = True
                metrics.record("escalate", session_id=holder.get("session_id"),
                               reason=reason)
                holder["escalate_reason"] = reason
                holder["tool_events"].append({
                    "name": ESCALATE_TOOL, "args": fargs, "ok": True,
                    "elapsed_ms": 0, "rows": 0})
                # Protocol integrity: every tool_call must have a matching tool message
                messages.append({"role": "assistant", "content": None,
                                 "tool_calls": [
                                     {"id": tc.id, "type": "function",
                                      "function": {"name": fname,
                                                   "arguments": tc.function.arguments}}]})
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "content": "已升级到全工具 Agent, 域限制解除。"})
                yield sse("stage", {"stage": "escalate",
                                    "message": f"子Agent申请全工具接管: {reason}"})
                yield sse("tool_call", {"tool": ESCALATE_TOOL, "args": fargs,
                                        "ok": True, "elapsed_ms": 0, "rows": 0})
                return

            if fname not in allowed:
                # Hallucinated tool name: anything outside the manifest (even if present
                # in the global registry) is rejected and redirected toward escalation
                batch.append((tc, fname, fargs, {
                    "ok": False, "tool": fname,
                    "error": f"当前子Agent未开放工具 {fname}。"
                             f"若确需该能力请调用 {ESCALATE_TOOL} 说明原因; "
                             f"否则用本域工具完成回答"}))
                continue
            report_lookup = fname in ("search_reports", "read_report")
            if report_lookup:
                report_batch_counts[fname] = report_batch_counts.get(fname, 0) + 1
                if report_batch_counts[fname] > MAX_REPORT_BATCH_SIZE:
                    batch.append((tc, fname, fargs, {
                        "ok": False, "tool": fname,
                        "error": f"本批 {fname} 已满 {MAX_REPORT_BATCH_SIZE} 项，此项尚未执行。"}))
                    continue
            if not report_lookup or report_batch_counts[fname] == 1:
                name_counts[fname] = name_counts.get(fname, 0) + 1
            if name_counts[fname] > MAX_SAME_TOOL_CALLS:
                batch.append((tc, fname, fargs, {
                    "ok": False, "tool": fname,
                    "error": (f"本次回答的 {fname} 已用完 {MAX_SAME_TOOL_CALLS} 批，该项尚未执行。"
                              if report_lookup else f"工具 {fname} 已达 {MAX_SAME_TOOL_CALLS} 次调用上限。")
                             + "请基于已取得的结果作答。"}))
                continue
            batch.append((tc, fname, fargs, None))

        # ---- stage events + repeat-call protection ----
        # batch/batch_size: same-round parallel markers; the frontend groups by round and matches latencies correctly
        batch_size = len(batch)
        for i, (tc, fname, fargs, _) in enumerate(batch):
            key = f"{fname}|{json.dumps(fargs, ensure_ascii=False, sort_keys=True)}"
            call_counts[key] = call_counts.get(key, 0) + 1
            yield sse("stage", {"stage": "tool",
                                "batch": round_no, "batch_size": batch_size,
                                "message": f"调用 {fname}({_fmt_tool_args(fargs)})…"})
            if call_counts[key] >= REPEAT_LIMIT:
                batch[i] = (tc, fname, fargs, {
                    "ok": False, "tool": fname,
                    "error": "该调用已重复执行多次且参数相同, 请勿再重复; "
                             "请基于已有结果直接回答用户"})

        # ---- Parallel execution (wall time is max, not sum) ----
        pending = [i for i, (_, _, _, env) in enumerate(batch) if env is None]
        if pending:
            results = await _execute_batch(
                [(batch[i][1], batch[i][2]) for i in pending])
            for i, env in zip(pending, results):
                batch[i] = (batch[i][0], batch[i][1], batch[i][2], env)

        # ---- Feed results back in original order: messages + events ----
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": tc.id, "type": "function", "function": {
                "name": fname, "arguments": tc.function.arguments}}
            for tc, fname, _, _ in batch
        ]})
        for tc, fname, fargs, env in batch:
            rows = 0
            table = _extract_table(env.get("data")) if env.get("ok") else None
            if table:
                rows = table["rows"]

            holder["tool_events"].append({
                "name": fname, "args": fargs, "ok": env.get("ok", False),
                "elapsed_ms": env.get("elapsed_ms", 0), "rows": rows})

            # Feed the tool result back to the LLM (truncation protection)
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "content": model_tool_result(env, MAX_RESULT_CHARS)})

            yield sse("tool_call", {
                "tool": fname, "args": fargs,
                "batch": round_no,
                "ok": env.get("ok", False),
                "elapsed_ms": env.get("elapsed_ms", 0), "rows": rows})
            metrics.record("tool", tool=fname, ok=env.get("ok", False),
                           ms=env.get("elapsed_ms", 0),
                           session_id=holder.get("session_id"))
            if table:
                yield sse("data", {"intent": "agent", "tool": fname,
                                   "data": table["data"],
                                   "columns": table["columns"],
                                   "rows": rows})

        if round_no == max_rounds:
            # Rounds exhausted: force a wrap-up (tools disabled, answer from data already gathered)
            messages.append({"role": "system", "content":
                             "已达工具调用轮数上限, 请立即基于已有信息给出最终中文回答。"})
            async for frame in ask(tool_choice="none"):
                yield frame
            streamed, message = holder.pop("round")
            holder["final_text"] = (message.content or "").strip()
            holder["answer_streamed"] = streamed > 0


async def run_agent_stream(text: str, session_id: Optional[str],
                           sse: SseFormatter,
                           fast_lane: Optional[bool] = None,
                           use_subagent: bool = True) -> AsyncIterator[str]:
    """Agent main loop (async generator emitting SSE frames; does not emit done — the api layer wraps up uniformly).

    Paths: fast lane (high-confidence simple query, zero LLM) -> domain subagent (L1 rules hit a
    single domain; 2-4 in-domain tools + escalate pseudo-tool) -> full-tool loop (miss / compound /
    escalated continuation).
    fast_lane defaults to config.yaml agent.fast_lane.enabled; explicit parameter wins
    (evaluation isolation: True forces on / False forces off).
    All events are teed through trajectory into logs/trajectories/ (replayable / attributable).
    """
    if fast_lane is None:
        fast_lane = FAST_LANE_ENABLED
    tee = trajectory.open_turn(session_id, text)

    def sse_tee(event: str, data: Any) -> str:
        tee(event, data)
        return sse(event, data)

    if fast_lane and _fast_path_intent(text):
        metrics.record("session_start", session_id=session_id, text=text, path="fast")
        async for chunk in _fast_query_stream(text, session_id, sse_tee):
            yield chunk
        metrics.record("session_end", session_id=session_id, ok=True)
        return

    from harness.llm import get_agent_llm
    from harness.mcp.bridge import openai_tools
    from harness.subagent import DOMAIN_DEFS, domain_manifest, route_domain

    llm = get_agent_llm()
    full_tools = openai_tools(include_write=False)   # sandbox: registered read-only tools
    messages: List[Dict[str, Any]] = [{"role": "system",
                                       "content": build_system_prompt()}]
    messages.extend(session.get_messages(session_id))
    messages.append({"role": "user", "content": text})
    session.append_user(session_id, text)

    holder: Dict[str, Any] = {}
    domain = route_domain(text) if use_subagent else None
    metrics.record("session_start", session_id=session_id, text=text,
                   path="subagent" if domain else "full")
    holder["session_id"] = session_id

    try:
        from harness.report_overview import is_report_overview, run_overview
        if use_subagent and is_report_overview(text, domain):
            async for ev in run_overview(llm, messages, text, holder, sse_tee):
                yield ev
        elif domain:
            d = DOMAIN_DEFS[domain]
            dtools = domain_manifest(domain)
            yield sse_tee("stage", {"stage": "agent",
                                    "message": f"意图路由: {d['label']}子Agent "
                                               f"({len(dtools) - 1} 个域内工具)"})
            messages.append({"role": "system", "content": d["prompt"]})
            async for ev in _decision_loop(llm, dtools, messages, sse_tee, holder):
                yield ev
            if holder.get("escalated"):
                yield sse_tee("stage", {"stage": "agent",
                                        "message": "升级: 全工具 Agent 接管…"})
                messages.append({"role": "system", "content":
                                 "域子Agent已申请升级, 全部只读工具现已开放, "
                                 "请基于已有结果继续完成任务并给出最终中文回答。"})
                async for ev in _decision_loop(llm, full_tools, messages,
                                               sse_tee, holder):
                    yield ev
        else:
            yield sse_tee("stage", {"stage": "agent", "message": "Agent 接管, 分析问题…"})
            async for ev in _decision_loop(llm, full_tools, messages, sse_tee, holder):
                yield ev

        final_text = holder.get("final_text") or ""
        tool_events = holder.get("tool_events") or []
        if not final_text:
            final_text = ("抱歉, 本轮未能生成有效回答 (模型输出为空)。"
                          "请换一种问法或稍后重试。")
            # The notice replaces any narration a tool round left on screen.
            holder.update(reset=True, answer_streamed=False)

        session.append_assistant(session_id, final_text, tool_events)
        metrics.record("session_end", session_id=session_id, ok=True)

        # The decision loop streams its final round; other paths hand over finished text.
        if not holder.get("answer_streamed"):
            yield _delta(sse_tee, holder, final_text)

    except Exception as e:  # noqa: BLE001 top-level catch-all, guarantees the error event is always emitted
        logger.error(f"Agent 循环异常: {e}", exc_info=True)
        session.append_assistant(
            session_id, f"[异常] {e}", holder.get("tool_events") or [])
        metrics.record("session_end", session_id=session_id, ok=False,
                       error=str(e)[:120])
        yield sse_tee("error", {"message": f"Agent 执行失败: {e}"})


# ---------- One-shot invocation (non-streaming, for debugging/testing) ----------
def run_agent(text: str, session_id: Optional[str] = None,
              fast_lane: Optional[bool] = None) -> Dict[str, Any]:
    """Synchronous entry: collects all events, returns {answer, tool_events} (fast_lane defaults to config)."""
    events: List[Dict[str, Any]] = []

    def _collect(event: str, data: Any) -> str:
        events.append({"event": event, **(data if isinstance(data, dict) else {})})
        return ""

    async def _run():
        async for _ in run_agent_stream(text, session_id, _collect, fast_lane=fast_lane):
            pass

    asyncio.run(_run())
    answer, parts = "", []
    for e in events:
        if e["event"] == "delta":
            if e.get("replace"):
                parts = []
            parts.append(e.get("text", ""))
    answer = "".join(parts)
    # The fast lane emits no tool_call events (only data); reconstruct tool facts from data events
    tool_events = [e for e in events if e["event"] == "tool_call"]
    if not tool_events:
        tool_events = [{"tool": e.get("tool", "query_financials"), "ok": True,
                        "rows": e.get("rows", 0), "elapsed_ms": 0}
                       for e in events if e["event"] == "data"]
    return {"answer": answer,
            "tool_events": tool_events,
            "error": next((e.get("message") for e in events
                           if e["event"] == "error"), None)}


if __name__ == "__main__":
    import sys
    t0 = time.time()
    q = sys.argv[1] if len(sys.argv) > 1 else "中际旭创最新的净利润怎么样"
    sid = sys.argv[2] if len(sys.argv) > 2 else "cli-debug"
    res = run_agent(q, session_id=sid)
    print(f"--- tools: {[ (t['tool'], t['ok']) for t in res['tool_events'] ]}")
    print(f"--- answer ({time.time()-t0:.1f}s):\n{res['answer']}")
    if res["error"]:
        print("ERROR:", res["error"])
