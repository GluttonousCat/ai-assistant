import { useEffect, useState } from 'react'
import { platformApi } from '../platformApi'
import IndustryLabel from './IndustryLabel'
import IntradayHalfHour from './IntradayHalfHour'
import TrendChart, { ChartPeriods } from './TrendChart'

const STATE_LABEL = { confirmed: '本轮确认', holding: '仍守突破位', failed: '确认失效' }
const TRACKING = { selection_mode: 'tracking' }
const HOURLY = { ...TRACKING, show_replay_watches: true }
const stamp = (value) => String(value || '').replace('T', ' ').slice(0, 16)
const number = (value) => Number.isFinite(value) ? value.toFixed(2) : '—'

export function ConfirmationChart({ row, runId, replay }) {
  const [frame, setFrame] = useState(null)
  const [timeframe, setTimeframe] = useState('60F')
  const [attempt, setAttempt] = useState(0)
  const [focus, setFocus] = useState(1)
  const code = row.ts_code
  const confirmation = row.confirmed_at || row.at
  const chartKey = `${runId}:${code}:${confirmation}:${timeframe}`
  const requestKey = `${chartKey}:${attempt}`
  const result = frame?.key === requestKey ? frame : null
  useEffect(() => {
    const controller = new AbortController()
    platformApi.marketIntradayChart(code, runId, timeframe, { signal: controller.signal }).then((chart) => {
      if (controller.signal.aborted) return
      if (chart.issue || !chart.data?.length) {
        setFrame({ key: requestKey, error: chart.issue || `本轮缺少 ${timeframe} 图表数据` })
        return
      }
      // The ranked watch can share this chart and mark a different origin.
      const bars = chart.data.map((bar) => ({ ...bar, tracking_signal: stamp(bar.bar_end) === stamp(confirmation) }))
      if (bars.some((bar) => bar.tracking_signal)) setFrame({ key: requestKey, bars })
      else setFrame({ key: requestKey, error: `图表缺少信号发生时的 ${timeframe} K线` })
    }).catch((e) => { if (!controller.signal.aborted) setFrame({ key: requestKey, error: e.message }) })
    return () => controller.abort()
  }, [code, runId, confirmation, timeframe, requestKey])
  return <div className="intraday-confirmation-detail">
    <IntradayHalfHour value={row.confirmation_30f} detail />
    {row.at ? <p>信号时间 {stamp(row.at).slice(5)} · 观察参考位 {number(row.level)}
      {Number.isFinite(row.support) && ` · 结构支撑 ${number(row.support)}`}
      {Number.isFinite(row.support_test_low) && ` · 回踩低点 ${number(row.support_test_low)}`}
      {Number.isFinite(row.pullback_volume_ratio) && ` · 回调量比 ${number(row.pullback_volume_ratio)}×`}</p>
      : <p>结构起点 {stamp(row.origin).slice(5)} · 确认收盘 {number(row.close)} · 本轮收盘 {number(row.last_close)} · 原防守位 {number(row.stop_price)}</p>}
    <div className="trend-chart-toolbar"><ChartPeriods value={timeframe} onChange={setTimeframe} periods={['30F', '60F']} label="信号图表周期" />
      <button className="trend-chart-reset" type="button" disabled={!result?.bars} onClick={() => setFocus((value) => value + 1)}>定位信号</button>
    </div>
    {result?.bars ? <TrendChart data={result.bars} timeframe={timeframe} config={row.at ? HOURLY : TRACKING} instrumentKey={chartKey}
      stop={row.stop_price ?? row.level} stopLabel={row.at ? '观察参考位' : '原结构防守'} referenceLabel={timeframe === '30F' ? '60F 信号收盘' : row.at ? `${replay ? '历史重算' : '已发布'} · ${row.label}` : '放量确认'} focusSignal={focus} />
      : result?.error ? <div className="trend-notice error" role="alert">{result.error} <button className="btn ghost" type="button" onClick={() => setAttempt((value) => value + 1)}>重新读取</button></div> : <p role="status">正在读取本轮 {timeframe} 图…</p>}
  </div>
}

export default function IntradayConfirmations({ rows, runId, industries, searching }) {
  const [selected, setSelected] = useState('')
  const [expanded, setExpanded] = useState(false)
  if (!rows) return null
  const shown = expanded ? rows : rows.slice(0, 3)
  return <section className="intraday-follow intraday-confirmations" aria-label="底部放量确认">
    <h3>底部放量确认 <small>未评分 · {rows.length} 只</small></h3>
    {rows.length ? <>
      <p>跟踪原有底部结构的突破与守稳，入场资格仍按候选规则判断。</p>
      <ul>{shown.map((row) => {
        const open = selected === row.ts_code
        return <li key={row.ts_code}>
          <button type="button" className="intraday-confirmation-row" aria-expanded={open}
            aria-label={`${row.name} ${open ? '收起' : '展开'}放量确认详情`} onClick={() => setSelected(open ? '' : row.ts_code)}>
            <span className="stock-name-line"><b>{row.name}</b><small>{row.ts_code}</small><IndustryLabel code={row.ts_code} industries={industries} /></span>
            <span>{stamp(row.confirmed_at).slice(11)} · {STATE_LABEL[row.state] || '待核验'}</span>
            <IntradayHalfHour value={row.confirmation_30f} />
            <span>突破 {number(row.level)} · 同时段量比 {number(row.slot_volume_ratio)}×</span>
            <span className={row.within_risk === false ? 'confirmation-over-limit' : ''}>确认时风险 {number(row.risk_pct)}%{row.within_risk === false ? ' · 超限' : ''}</span>
            <span className="confirmation-chart-toggle">{open ? '收起图表' : '查看 60F'}</span>
          </button>
          {open && <ConfirmationChart row={row} runId={runId} />}
        </li>
      })}</ul>
      {rows.length > 3 && <button type="button" className="trend-chart-reset" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? '收起其余标的' : `查看其余 ${rows.length - 3} 只`}
      </button>}
    </> : <p>{searching ? '没有与搜索匹配的底部确认。' : '本日截至当前轮次暂无放量确认。'}</p>}
  </section>
}
