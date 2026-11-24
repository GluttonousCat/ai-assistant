import { useState } from 'react'
import { ConfirmationChart } from './IntradayConfirmations'

export default function HourlyWatches({ rows, runId }) {
  const [selected, setSelected] = useState('')
  const [all, setAll] = useState(false)
  if (!rows) return null
  return <section className="intraday-follow intraday-confirmations">
    <h3>60F 量价启动观察 <small>未评分 · {rows.length} 条</small></h3>
    <p>按信号时间排列。开仓资格由盘后策略单独核验。</p>
    <ul>{(all ? rows : rows.slice(0, 5)).map((row) => {
      const key = row.ts_code + row.at
      return <li key={key}><button className="intraday-confirmation-row" aria-expanded={selected === key}
        onClick={() => setSelected(selected === key ? '' : key)}>
        <b>{row.name} <small>{row.ts_code}</small></b><span>{row.at.slice(11, 16)} · {row.label}</span>
        <span>量比 {row.volume_ratio.toFixed(2)}× · 结构风险 {row.risk_pct.toFixed(2)}%</span></button>
        {selected === key && <ConfirmationChart row={row} runId={runId} />}</li>
    })}</ul>
    {rows.length > 5 && <button className="trend-chart-reset" onClick={() => setAll(!all)}>{all ? '收起' : '查看全部'}</button>}
  </section>
}
