import { useEffect, useState } from 'react'
import { platformApi } from '../platformApi'
import './limitBoard.css'

const filters = ['全部', '单股撑盘', '权重与多数背离', '多数共涨', '多数共跌', '分化', '样本不足']
const pct = value => value == null ? '—' : (value > 0 ? '+' : '') + value.toFixed(2) + '%'

export default function ClosingReview({ revision }) {
  const [date, setDate] = useState('')
  const [filter, setFilter] = useState('全部')
  const [report, setReport] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(true)
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    setBusy(true)
    setError('')
    platformApi.marketClosingReview(date, { signal: controller.signal }).then(data => {
      if (!controller.signal.aborted) setReport(data)
    }).catch(e => {
      if (!controller.signal.aborted) setError(e.message)
    }).finally(() => {
      if (!controller.signal.aborted) setBusy(false)
    })
    return () => controller.abort()
  }, [date, revision, retry])
  const rows = report?.sectors || []
  const counts = Object.fromEntries(filters.map(key => [key, rows.filter(r => key === '全部' || r.state === key).length]))
  const lowMajority = rows.filter(r => ['单股撑盘', '权重与多数背离'].includes(r.state) && r.lows > r.count / 2)
  const visible = rows.filter(r => filter === '全部' || r.state === filter)
  return <section className="limit-board" aria-busy={busy}>
    <header className="limit-toolbar"><h2>行业收盘复盘</h2><div className="limit-controls">
      <select aria-label="复盘交易日" value={date} onChange={e => setDate(e.target.value)}>
        <option value="">最近收盘</option>{report?.dates.map(d => <option key={d}>{d}</option>)}
      </select>
    </div></header>
    {busy ? <p role="status">正在读取收盘行情…</p> : error ? <p role="alert">{error} <button className="btn ghost" onClick={() => setRetry(n => n + 1)}>重试</button></p> : report && <>
      <div className="limit-history"><h2>{report.day} · {counts['多数共涨']} 个行业多数共涨，{counts['多数共跌']} 个多数共跌</h2>
        <p>有 {counts['单股撑盘'] + counts['权重与多数背离']} 个行业加权持平或上涨、个股中位数下跌。其中 {counts['单股撑盘']} 个剔除最大正贡献股后转跌。</p>
        {lowMajority.length > 0 && <p>其中 {lowMajority.map(r => r.industry).join('、')} 有过半有效个股创 20 日收盘新低。</p>}
        <span className="limit-source">沪深非 ST 池 {report.universe} 只 · {rows.length} 个二级行业 · {report.unclassified} 只缺少行业归属</span>
      </div>
      <div className="limit-detail"><div className="limit-detail-head"><h2>行业明细</h2></div>
        <div className="limit-tiers">{filters.filter(k => counts[k] || k === filter).map(k =>
          <button key={k} aria-pressed={filter === k} onClick={() => setFilter(k)}>{k} <span>{counts[k]}</span></button>)}</div>
        <div className="limit-table-scroll"><table className="limit-table"><thead><tr>
          {['行业','参与情况','加权涨幅','个股中位数','上涨 / 有效','创收盘新低 / 可比','最大正贡献股','剔除后涨幅'].map(k => <th key={k}>{k}</th>)}
        </tr></thead><tbody>{visible.map(r => <tr key={r.industry}><td>{r.industry}</td><td>{r.state}</td>
          <td>{pct(r.weighted)}</td><td>{pct(r.median)}</td><td>{r.advances} / {r.count}</td><td>{r.lows} / {r.history}</td>
          <td>{r.leader || '—'}</td><td>{pct(r.ex_leader)}</td></tr>)}</tbody></table></div>
        {!visible.length && <p>该交易日没有这类行业。</p>}
      </div>
      <details className="limit-history"><summary>计算口径与覆盖</summary>
        <p>按当前申万二级行业归类，以上一交易日流通市值加权估算行业涨跌。剔除最大正贡献股后，其余股票重新加权。结果与官方行业指数的成分及权重可能不同。</p>
        <p>新低指当日复权收盘价低于此前 20 个交易日的全部收盘价，仅计入历史完整的股票。有效涨跌不足 5 只、覆盖不足行业样本的 90% 或有效股票缺权重时，行业标为样本不足。</p>
      </details>
    </>}
  </section>
}
