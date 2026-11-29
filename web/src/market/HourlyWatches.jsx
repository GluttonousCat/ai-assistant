import { useState } from 'react'
import { ConfirmationChart } from './IntradayConfirmations'
import IndustryLabel from './IndustryLabel'
import IntradayHalfHour from './IntradayHalfHour'

const PAGE_SIZE = 8
const number = (value) => Number.isFinite(value) ? value.toFixed(2) : '—'

export default function HourlyWatches({ rows, runId, version, industries, scores, searching, replay }) {
  const [selected, setSelected] = useState('')
  const [kind, setKind] = useState('')
  const [page, setPage] = useState(1)
  if (!rows) return null
  const kinds = [...new Set(rows.map((row) => row.label))]
  const filtered = kind ? rows.filter((row) => row.label === kind) : rows
  const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE))
  const current = Math.min(page, pages)
  const shown = filtered.slice((current - 1) * PAGE_SIZE, current * PAGE_SIZE)
  return <section className="intraday-follow intraday-confirmations hourly-watches" aria-label="60F 量价启动观察">
    <div className="hourly-watch-heading"><h3>60F 量价启动观察 <small>{new Set(filtered.map((row) => row.ts_code)).size} 只 · {filtered.length} 次信号</small></h3>
      {kinds.length > 0 && <select aria-label="量价信号类型" value={kind} onChange={(e) => {
        setKind(e.target.value)
        setPage(1)
        setSelected('')
      }}>
        <option value="">全部量价信号</option>
        {kinds.map((label) => <option key={label}>{label}</option>)}
      </select>}
    </div>
    {shown.length ? <>
      <p>每次启动按发生时间单列，点击可定位对应的 60F。盘后再核验开仓资格。</p>
      <ul>{shown.map((row) => {
        const key = `${row.ts_code}:${row.at}:${row.label}`
        const open = selected === key
        const clock = row.at.slice(11, 16)
        // The first archive format recorded distance only; its cap was 4%.
        const withinRisk = row.within_risk ?? (version === 1 && Number.isFinite(row.risk_pct)
          ? row.risk_pct > 0 && row.risk_pct <= 4 : null)
        return <li key={key}><button type="button" className="intraday-confirmation-row hourly-watch-row" aria-expanded={open}
          aria-label={`${row.name} ${clock} ${row.label} ${open ? '收起' : '查看'}60F`} onClick={() => setSelected(open ? '' : key)}>
          <span className="stock-name-line"><b>{row.name}</b><small>{row.ts_code}</small><IndustryLabel code={row.ts_code} industries={industries} />
            {scores.has(row.ts_code) && <small className="hourly-score">本轮评分 {number(scores.get(row.ts_code))}</small>}</span>
          <span className="hourly-watch-event"><time dateTime={row.at}>{clock}</time> {row.label}</span>
          <IntradayHalfHour value={row.confirmation_30f} />
          <span>同时段量比 {number(row.volume_ratio)}×</span>
          <span className={withinRisk === false ? 'confirmation-over-limit' : ''}>结构风险 {number(row.risk_pct)}%{row.max_entry_risk_pct != null && ` / 上限 ${row.max_entry_risk_pct}%`}{withinRisk === false ? ' · 超限' : withinRisk === true ? ' · 限内' : ''}</span>
          <span className="confirmation-chart-toggle">{open ? '收起图表' : '查看 60F'}</span></button>
          {open && <ConfirmationChart row={row} runId={runId} replay={replay} />}</li>
      })}</ul>
      {pages > 1 && <nav className="hourly-watch-pages" aria-label="量价信号分页">
        <button type="button" className="trend-chart-reset" disabled={current === 1} onClick={() => setPage(current - 1)}>上一页</button>
        <small aria-live="polite">{current} / {pages}</small>
        <button type="button" className="trend-chart-reset" disabled={current === pages} onClick={() => setPage(current + 1)}>下一页</button>
      </nav>}
    </> : <p>{searching ? '没有与搜索匹配的量价信号。' : '本轮暂无量价启动信号。'}</p>}
  </section>
}
