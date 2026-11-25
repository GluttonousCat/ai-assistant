import { useEffect, useRef, useState } from 'react'
import { platformApi } from '../platformApi'
import './limitBoard.css'

const POOLS = { up: '涨停', broken: '炸板', down: '跌停' }
const money = (value) => value == null ? '—' : value >= 1e8 ? `${(value / 1e8).toFixed(2)}亿` : `${(value / 1e4).toFixed(0)}万`
const number = (value, digits = 2) => value == null ? '—' : value.toFixed(digits)
const percent = (value) => value == null ? '—' : `${number(value)}%`
function groupBy(rows, key) {
  const groups = new Map()
  for (const row of rows) {
    const value = row[key]
    if (!groups.has(value)) groups.set(value, [])
    groups.get(value).push(row)
  }
  return [...groups]
}

const difference = (current, previous, format = String) => {
  if (previous == null) return '—'
  const delta = current - previous
  return `${delta < 0 ? '−' : '+'}${format(Math.abs(delta))}`
}

function MarketTotals({ snapshot, previous, pool, onPool }) {
  const { market, pools } = snapshot
  const total = pools.up.length + pools.broken.length
  return <div className="limit-totals">
    <div className="limit-total"><span>A股成交额</span><strong>{money(market.turnover)}</strong><small>较前一交易日 {difference(market.turnover, previous?.turnover, money)}</small></div>
    <div className="limit-total"><span>上涨 / 下跌</span><strong><em className="limit-rise">{market.advancing}</em><i>/</i><em className="limit-fall">{market.declining}</em></strong><small>平盘 {market.flat} 家</small></div>
    {Object.entries(POOLS).map(([key, label]) => <button type="button" key={key} className={`limit-total limit-total-${key}`} aria-pressed={pool === key} onClick={() => onPool(key)}>
      <span>{label}家数</span><strong>{pools[key].length}</strong><small>{key === 'broken' && total ? `炸板率 ${(pools.broken.length / total * 100).toFixed(1)}%` : `较前一交易日 ${difference(pools[key].length, previous?.counts[key])}`}</small>
    </button>)}
  </div>
}

function SessionHistory({ history, selected, onDate }) {
  const scrollRef = useRef(null)
  const max = Math.max(1, ...history.map((day) => day.highest))
  useEffect(() => {
    const scroll = scrollRef.current
    const marker = scroll.querySelector('[aria-current]')
    if (!marker) return
    const viewport = scroll.getBoundingClientRect()
    const cell = marker.getBoundingClientRect()
    if (cell.right > viewport.right) scroll.scrollLeft += cell.right - viewport.right
    if (cell.left < viewport.left) scroll.scrollLeft += cell.left - viewport.left
  }, [selected])
  return <section className="limit-history" aria-label="最近连板高度">
    <div className="limit-history-title"><h2>连板高度</h2><span>最近 {history.length} 个已发布交易日</span></div>
    <div className="limit-history-scroll" ref={scrollRef}><div className="limit-history-grid">
      {[...history].reverse().map((day) => <button type="button" key={day.trade_date} aria-current={day.trade_date === selected ? 'date' : undefined} onClick={() => onDate(day.trade_date)} title={`${day.trade_date} · ${day.leaders.join('、') || '无涨停'}`}>
        <span className="limit-history-bar"><span style={{ height: `${day.highest / max * 100}%` }} /><b>{day.highest || '—'}</b></span>
        <time dateTime={day.trade_date}>{day.trade_date.slice(5)}</time><small>{day.leaders[0] || '无涨停'}{day.leaders.length > 1 && ` +${day.leaders.length - 1}`}</small>
      </button>)}
    </div></div>
  </section>
}

function ConceptTags({ tags, counts, selected }) {
  const [expanded, setExpanded] = useState(false)
  if (!tags?.length) return <span className="limit-concept-empty">{tags ? '—' : '待补'}</span>
  const ranked = [...tags].sort((a, b) => Number(b === selected) - Number(a === selected) || (counts.get(b) ?? 0) - (counts.get(a) ?? 0))
  return <div className="limit-concept-tags">
    {(expanded ? ranked : ranked.slice(0, 3)).map((name) => <span key={name} className={name === selected ? 'selected' : ''}>{name}</span>)}
    {tags.length > 3 && <button type="button" aria-expanded={expanded} aria-label={expanded ? '收起概念' : `展开其余 ${tags.length - 3} 个概念`} onClick={() => setExpanded(!expanded)}>{expanded ? '收起' : `+${tags.length - 3}`}</button>}
  </div>
}

function StockTable({ groups, pool, memberships, counts, selected }) {
  const up = pool === 'up'
  const down = pool === 'down'
  return <div className="limit-table-scroll" tabIndex={0} role="region" aria-label={`${POOLS[pool]}股池，可横向滚动`}>
    <table className="limit-table"><thead><tr>
      <th scope="col">股票</th><th scope="col" className="limit-concept-cell">概念板块</th><th scope="col">收盘价</th><th scope="col">涨跌幅</th><th scope="col">{down ? '连续跌停' : '几天几板'}</th><th scope="col">换手率</th>
      {pool !== 'broken' && <th scope="col">封单额</th>}
      <th scope="col">流通市值</th>{!down && <th scope="col">首次封板</th>}{pool !== 'broken' && <th scope="col">最后封板</th>}
      <th scope="col">开板次数</th>
    </tr></thead>
      {groups.map(([industry, rows]) => <tbody key={industry}>
        <tr className="limit-group"><th colSpan={up ? 11 : down ? 10 : 9} scope="rowgroup">{industry} <span>{rows.length} 只</span><small>合计成交 {money(rows.every((row) => row.amount != null) ? rows.reduce((sum, row) => sum + row.amount, 0) : null)}</small></th></tr>
        {rows.map((row) => <tr className="limit-stock" key={row.ts_code}>
          <th scope="row"><strong>{row.name}</strong><span>{row.ts_code} · {row.board}</span></th>
          <td className="limit-concept-cell"><ConceptTags tags={memberships[row.ts_code]} counts={counts} selected={selected} /></td>
          <td>{number(row.price)}</td><td className={row.change_pct > 0 ? 'limit-rise' : row.change_pct < 0 ? 'limit-fall' : ''}>{row.change_pct > 0 && '+'}{percent(row.change_pct)}</td>
          <td>{down ? row.streak ?? '—' : row.recent_hits > 1 ? `${row.recent_days}天${row.recent_hits}板` : up ? '首板' : '—'}</td>
          <td>{percent(row.turnover_pct)}</td>{pool !== 'broken' && <td>{money(row.seal_amount)}</td>}<td>{money(row.float_mv)}</td>
          {!down && <td>{row.first_seal || '—'}</td>}{pool !== 'broken' && <td>{row.last_seal || '—'}</td>}<td>{row.open_count ?? '—'}</td>
        </tr>)}
      </tbody>)}
    </table>
  </div>
}

export default function LimitBoard() {
  const [day, setDay] = useState('')
  const [response, setResponse] = useState(null)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [pool, setPool] = useState('up')
  const [board, setBoard] = useState('')
  const [search, setSearch] = useState('')
  const [streak, setStreak] = useState(null)
  const [concept, setConcept] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    setBusy(true)
    setError('')
    platformApi.marketLimitBoard(day, { signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) setResponse(result)
    }).catch((error) => {
      if (!controller.signal.aborted) setError(error.message)
    }).finally(() => {
      if (!controller.signal.aborted) setBusy(false)
    })
    return () => controller.abort()
  }, [day, refresh])

  const snapshot = response?.snapshot
  const rows = snapshot?.pools[pool] || []
  const limitUps = snapshot?.pools.up || []
  const tiers = groupBy(limitUps, 'streak').sort(([a], [b]) => b - a)
  const memberships = response?.concepts?.by_stock || {}
  const counts = new Map()
  for (const row of limitUps) {
    for (const name of memberships[row.ts_code] || []) counts.set(name, (counts.get(name) || 0) + 1)
  }
  const leading = [...counts].filter(([, count]) => count >= 2).sort(([a, ac], [b, bc]) => bc - ac || a.localeCompare(b, 'zh-CN')).slice(0, 8)
  const boards = [...new Set(rows.map((row) => row.board))]
  const query = search.trim().toUpperCase()
  const filtered = rows.filter((row) => (!board || row.board === board) && (!streak || row.streak === streak)
    && (!concept || memberships[row.ts_code]?.includes(concept))
    && (!query || [row.ts_code, row.name, row.industry, ...(memberships[row.ts_code] || [])].some((text) => text.toUpperCase().includes(query))))
  const groups = groupBy(filtered, 'industry')
    .sort(([nameA, a], [nameB, b]) => b.length - a.length || nameA.localeCompare(nameB, 'zh-CN'))
  function selectDate(date) {
    setDay(date)
    setBoard('')
    setStreak(null)
    setConcept('')
  }
  function selectPool(kind) {
    setPool(kind)
    setBoard('')
    setStreak(null)
  }
  function selectConcept(name) {
    selectPool('up')
    setSearch('')
    setConcept((value) => value === name ? '' : name)
  }

  return <div className="limit-board" aria-busy={busy}>
    <div className="limit-toolbar">
      <div><h2>盘后复盘</h2><span>{snapshot ? `${snapshot.trade_date} · 收盘快照` : '交易日 17:00 更新'}</span></div>
      <div className="limit-controls">
        <select aria-label="交易日期" value={day} onChange={(event) => selectDate(event.target.value)}>
          <option value="">最近已发布</option>{response?.dates.map((date) => <option key={date} value={date}>{date}</option>)}
        </select>
        <button type="button" className="btn ghost" disabled={busy} onClick={() => setRefresh((value) => value + 1)}>{busy ? '读取中…' : '刷新快照'}</button>
      </div>
    </div>
    {error && <div className="trend-notice error" role="alert">{error}</div>}
    {!busy && !error && !snapshot && <div className="trend-placeholder">涨停看板还没有盘后快照。</div>}
    {busy && !snapshot && <div className="trend-placeholder" role="status">正在读取盘后快照…</div>}
    {snapshot && <>
      {!day && response.expected_date > snapshot.trade_date && <p className="trend-notice">{response.expected_date} 快照待发布，当前展示 {snapshot.trade_date}。</p>}
      <MarketTotals snapshot={snapshot} previous={response.previous} pool={pool} onPool={selectPool} />
      <SessionHistory history={response.history} selected={snapshot.trade_date} onDate={selectDate} />
      <section className="limit-detail" aria-label="涨跌停明细">
        <div className="limit-detail-head">
          <div><h2>{POOLS[pool]}明细 <span>{filtered.length} / {rows.length} 只</span></h2><p>按东方财富行业分组</p></div>
          <div className="limit-controls">
            <input type="search" aria-label="搜索股票、行业或概念" placeholder="股票、行业或概念" value={search} onChange={(event) => setSearch(event.target.value)} />
            <select aria-label="上市板块" value={board} onChange={(event) => setBoard(event.target.value)}><option value="">全部板块</option>{boards.map((name) => <option key={name}>{name}</option>)}</select>
          </div>
        </div>
        {leading.length > 0 && <div className="limit-concept-leaders" aria-label="同概念涨停家数">
          <span>同概念涨停</span>{leading.map(([name, count]) => <button type="button" key={name} aria-pressed={name === concept} onClick={() => selectConcept(name)}>{name} <b>{count}</b></button>)}
        </div>}
        {tiers.length > 0 && <div className="limit-tiers" aria-label="连板梯队筛选">
          {tiers.map(([level, stocks]) => <button type="button" key={level} aria-pressed={pool === 'up' && streak === level} title={stocks.map((row) => row.name).join('、')} onClick={() => {
            setBoard('')
            setPool('up')
            setStreak((value) => value === level ? null : level)
          }}><b>{level === 1 ? '首板' : `${level} 连板`}</b><span>{stocks.length} 只</span></button>)}
        </div>}
        {groups.length ? <StockTable key={`${snapshot.trade_date}:${pool}`} groups={groups} pool={pool} memberships={memberships} counts={counts} selected={concept} /> : <div className="trend-placeholder">{rows.length ? '没有符合当前筛选的股票。' : `当日${POOLS[pool]}股池为空。`}</div>}
      </section>
      <p className="limit-source">榜单、行业与概念归属来自东方财富，成交额及涨跌家数由 Tushare A 股日线汇总。{response.concepts && `概念采集于 ${response.concepts.observed_on}，同概念家数按所选交易日的涨停名单统计。涨停原因需结合当日事件判断。`}</p>
    </>}
  </div>
}
