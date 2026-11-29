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
  policy: '突破确认 · 市况未放行', tracking: '跟踪此前试仓信号', broken: '支撑失守', expired: '未获确认', missing: '缺少确认线',
}

const marketLabels = { improving: '上攻待确认', recovery: '回暖已确认', stress: '转弱暂停', neutral: '常态', insufficient: '覆盖不足' }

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
    <p>{reading ? <>盘中情绪 · {marketLabels[reading.state]}{reading.advance_pct != null && ` · 较前收上涨 ${reading.advance_pct}% · 本半小时收阳 ${reading.positive_bar_pct}%`}。上攻后守住涨幅或继续走强，可重启小额试仓。</> : '本轮沿用前一交易日市况。'}</p>
    <div className="half-probe-grid">{rows.slice(0, count).map(r =>
      <article key={r.ts_code + r.at}><b>{r.name} <small>{r.ts_code}</small></b><strong>{states[r.state]}</strong>
        <span>{r.at.slice(11, 16)} 上试 · 量比 {r.volume_ratio.toFixed(2)}× · 阻力 {r.resistance}</span>
        {r.price != null && <span>{r.confirmed_at.slice(11, 16)} 确认 {r.price} · 防守 {r.stop} · 风险 {r.risk_pct}% / 上限 {r.risk_limit_pct}%</span>}
        {r.market_state && <span>确认时市况 · {marketLabels[r.market_state]}{r.state !== 'trial' && r.trial_at_confirmation_pct > 0 && ` · 当时首笔上限 ${r.trial_at_confirmation_pct}%`}</span>}
        {r.state === 'trial' && <b>首笔上限 {r.position_pct}% 净值</b>}
        {r.invalidated_at && <span>{r.invalidated_at.slice(11, 16)} 跌破防守</span>}
        <button aria-expanded={selection === r.ts_code + r.at} onClick={() => setSelection(selection === r.ts_code + r.at ? '' : r.ts_code + r.at)}>查看 30F 走势</button>
      </article>)}</div>
    {selected && <><b>{selected.name} · {selected.at.slice(11, 16)} 上试</b><ProbeChart key={report.run_id + selection} event={selected} runId={report.run_id} /></>}
    {!rows.length && <small>本轮没有符合条件的记录</small>}
    {count < rows.length && <button onClick={() => setCount(count + 24)}>显示更多（共 {rows.length} 条）</button>}
  </section>
}
