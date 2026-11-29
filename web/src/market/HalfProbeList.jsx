import { useEffect, useMemo, useState } from 'react'
import { platformApi } from '../platformApi'
import TrendChart from './TrendChart'
import { searchStockRows } from './stockList'

function ProbeChart({ event, runId }) {
  const [result, setResult] = useState(null)
  useEffect(() => {
    const controller = new AbortController()
    platformApi.halfProbeChart(event.ts_code, runId, event.at, { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) setResult(value) })
      .catch(error => { if (!controller.signal.aborted) setResult({ issue: error.message }) })
    return () => controller.abort()
  }, [runId, event.ts_code, event.at])
  if (!result || result.issue) return <p>{result?.issue || '读取 30F 走势…'}</p>
  return <div className="trend-chart-viewport"><TrendChart data={result.data} instrumentKey={runId + event.ts_code + event.at}
    config={result.config} timeframe="30F" stop={event.stop} stopLabel="局部防守" focusSignal={1} /></div>
}

const states = {
  trial: '首笔试仓候选', watch: '放量上试', risk: '突破确认 · 超出风险上限',
  policy: '突破确认 · 暂停试仓', tracking: '跟踪此前试仓信号', broken: '支撑失守', expired: '未获确认', missing: '缺少确认线',
}

const marketLabels = { improving: '普遍上攻', recovery: '回暖延续', stress: '市场普跌', neutral: '常态', insufficient: '覆盖不足' }
const pauseReasons = {
  systemic_selloff: '确认时市场普跌', market_coverage: '当时市场数据覆盖不足',
  unknown_policy: '缺少有效的盘前风险预算', zero_exposure: '组合仓位上限为零',
}

export default function HalfProbeList({ report, query, industries }) {
  const [filter, setFilter] = useState('signals')
  const [count, setCount] = useState(12)
  const [selection, setSelection] = useState('')
  const rows = useMemo(() => {
    return searchStockRows(report.data, query || '', industries).filter(r => filter === 'all'
      || (filter === 'signals' && !['expired', 'missing'].includes(r.state)) || (filter === 'active'
      ? ['trial', 'watch'].includes(r.state) : r.state === filter))
      .sort((a, b) => b.at.localeCompare(a.at) || b.volume_ratio - a.volume_ratio)
  }, [report, query, filter, industries])
  const selected = rows.slice(0, count).find(r => r.ts_code + r.at === selection)
  const reading = report.market_tape?.[report.as_of]
  return <section className="half-probes"><header><h3>30F 提前观察</h3>
    <small>{report.historical_replay && '历史回放 · '}{report.as_of.slice(0, 16)} · 覆盖 {report.covered}/{report.universe} 只</small>
    <select aria-label="30F观察状态" value={filter} onChange={e => { setFilter(e.target.value); setCount(12) }}>
      <option value="signals">观察及突破记录</option><option value="active">当前观察与试仓</option>{Object.entries(states).map(([key, label]) =>
        <option key={key} value={key}>{label}</option>)}<option value="all">全部记录</option></select></header>
    <p>{reading ? <>市场参与度 · {marketLabels[reading.state]}{reading.advance_pct != null && ` · 较前收上涨 ${reading.advance_pct}% · 本半小时收阳 ${reading.positive_bar_pct}%`}</> : '本轮沿用前一交易日市况。'}
      {report.probe_policy_revision === 'stock-led-v2' && '。个股放量突破并守住支撑后确认。首笔上限为观察估算，正式订单见盘后筛选。'}</p>
    <div className="half-probe-grid">{rows.slice(0, count).map(r =>
      <article key={r.ts_code + r.at}><b>{r.name} <small>{r.ts_code}</small></b><strong>{states[r.state]}</strong>
        <span>{r.at.slice(11, 16)} 上试 · 量比 {r.volume_ratio.toFixed(2)}× · 阻力 {r.resistance}</span>
        {r.price != null && <><span>{r.confirmed_at.slice(11, 16)} 收盘突破 {r.price}{r.confirmation_ratio != null && ` · 量比 ${r.confirmation_ratio.toFixed(2)}×`}</span>
          <span>防守 {r.stop} · 风险 {r.risk_pct}% / 上限 {r.risk_limit_pct}%</span></>}
        {r.market_state && <span>确认时市况 · {marketLabels[r.market_state]}{r.state !== 'trial' && r.trial_at_confirmation_pct > 0 && ` · 当时首笔上限 ${r.trial_at_confirmation_pct}%`}</span>}
        {r.pause_reason && <span>暂停原因 · {pauseReasons[r.pause_reason] || '风控约束'}</span>}
        {r.sizing_basis === 'cautious_probe' && r.trial_at_confirmation_pct > 0 && <span>防守期 · 使用小额试仓预算</span>}
        {r.state === 'trial' && <b>首笔上限 {r.position_pct}% 净值</b>}
        {r.invalidated_at && <span>{r.invalidated_at.slice(11, 16)} 跌破防守</span>}
        <button aria-expanded={selection === r.ts_code + r.at} onClick={() => setSelection(selection === r.ts_code + r.at ? '' : r.ts_code + r.at)}>查看 30F 走势</button>
      </article>)}</div>
    {selected && <><b>{selected.name} · {selected.at.slice(11, 16)} 上试</b><ProbeChart key={report.run_id + selection} event={selected} runId={report.run_id} /></>}
    {!rows.length && <small>本轮没有符合条件的记录</small>}
    {count < rows.length && <button onClick={() => setCount(count + 24)}>显示更多（共 {rows.length} 条）</button>}
  </section>
}
