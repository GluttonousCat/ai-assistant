import MarketBreadth from './MarketBreadth'
import { useEffect, useMemo, useState } from 'react'
import { platformApi } from '../platformApi'
import { startPolling } from '../lib/polling'
import OpportunityBadge from './OpportunityBadge'
import ScreenVersionBadge from './ScreenVersionBadge'
import IndustryLabel from './IndustryLabel'
import IntradayFollowUp from './IntradayFollowUp'
import IntradayConfirmations from './IntradayConfirmations'
import IntradayHalfHour from './IntradayHalfHour'
import HalfProbeList from './HalfProbeList'
import HourlyWatches from './HourlyWatches'
import { compareStockScores, searchStockRows } from './stockList'
import { opportunityFor } from './opportunities'
import TrendChart, { ChartPeriods } from './TrendChart'
import './intraday.css'

const EMPTY = []
const OBSERVATION = { selection_mode: 'tracking' }
const SLOTS = ['10:30', '11:30', '14:00', '15:00']

function observationLabel(row) {
  if (row.watch_status === 'unknown') return '首次达标时间待核验'
  if (!row.new_today) return '延续观察'
  if (!row.watch_since) return '今日新结构'
  const clock = row.watch_since.slice(11, 16)
  return row.watch_status === 'new_structure' ? `${clock} 新结构达标` : `${clock} 转入观察`
}

export default function IntradayWatch({ industries, query, onQueryChange }) {
  const [report, setReport] = useState(null)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const [code, setCode] = useState('')
  const [kind, setKind] = useState('')
  const [stage, setStage] = useState('new')
  const [chart, setChart] = useState(null)
  const [chartError, setChartError] = useState('')
  const [timeframe, setTimeframe] = useState('60F')
  const [reset, setReset] = useState(0)
  const [focus, setFocus] = useState(0)
  useEffect(() => {
    setBusy(true)
    return startPolling(async (signal) => {
      try {
        const next = await platformApi.marketIntraday({ signal })
        if (!signal.aborted) {
          setReport((previous) => previous?.run_id === next.run_id && previous?.created_at === next.created_at
            && Boolean(previous?.follow_up) === Boolean(next.follow_up)
            && Boolean(previous?.base_confirmations) === Boolean(next.base_confirmations)
            && previous?.half_hour_version === next.half_hour_version
            && previous?.half_probes?.as_of === next.half_probes?.as_of
            && previous?.half_probes?.probe_policy_revision === next.half_probes?.probe_policy_revision
            && JSON.stringify(previous?.schedule) === JSON.stringify(next.schedule) ? previous : next)
          setError('')
        }
      } finally { if (!signal.aborted) setBusy(false) }
    }, { pauseWhenHidden: true, onError: (error) => setError(error.message) })
  }, [revision])
  const candidates = report?.data || EMPTY
  const scores = useMemo(() => new Map(candidates.map((stock) => [stock.ts_code, stock.score])), [candidates])
  const matches = useMemo(() => ({
    candidates: searchStockRows(candidates, query, industries),
    watches: searchStockRows(report?.hourly_watches, query, industries),
    confirmations: searchStockRows(report?.base_confirmations, query, industries),
    followup: searchStockRows(report?.follow_up, query, industries),
  }), [report, candidates, query, industries])
  const rows = useMemo(() => matches.candidates.filter((r) =>
    (!kind || opportunityFor(r).key === kind)
    && (!stage || (stage === 'new' ? r.new_today : !r.new_today))).sort(compareStockScores), [matches.candidates, kind, stage])
  useEffect(() => { if (!rows.some((r) => r.ts_code === code)) setCode(rows[0]?.ts_code || '') }, [rows, code])
  const selected = rows.find((r) => r.ts_code === code)
  const identity = selected && report?.run_id ? `${report.run_id}:${report.created_at}:${code}:${timeframe}:${revision}` : ''
  useEffect(() => {
    if (!identity) return
    const controller = new AbortController()
    setChartError('')
    platformApi.marketIntradayChart(code, report.run_id, timeframe, { signal: controller.signal }).then((r) => {
      if (!controller.signal.aborted) setChart({ identity, value: r })
    }).catch((e) => { if (!controller.signal.aborted) setChartError(e.message) })
    return () => controller.abort()
  }, [identity, code, report?.run_id, timeframe])
  const detail = chart?.identity === identity ? chart.value : null
  const slots = report?.slots || SLOTS.filter((slot) => slot <= String(report?.as_of).slice(11, 16))
  const job = report?.schedule
  const working = ['collecting', 'scanning'].includes(job?.status)
  const progress = job?.progress

  return <section className="intraday-watch">
    <header className="intraday-header"><div><h2>盘中60F观察</h2><p>交易日四次更新，跟踪 60F 结构与两根原生 30F 的量价表现。</p></div><button className="btn ghost" disabled={busy} onClick={() => setRevision((v) => v + 1)}>{busy ? '读取中…' : '刷新观察结果'}</button></header>
    <div className="intraday-sessions" aria-label="60F自动更新时间">{SLOTS.map((slot) => <span key={slot} className={slots.includes(slot) ? 'complete' : ''}><b>{slot}</b><small>收盘</small></span>)}<p>收盘2分钟后开始更新 · 页面每分钟检查新结果</p></div>
    {working && <div className="intraday-job" role="status">正在{job.status === 'collecting' ? '采集' : '计算'} {job.run_id.replace('_', ' · ')}{progress?.total ? `：${progress.completed} / ${progress.total}只` : '…'}。完成后自动显示新名单。</div>}
    {job?.status === 'error' && <div className="trend-notice" role="status">本轮更新尚未完成，{job.attempts >= 3 ? '已达本轮重试上限，将等待下一时点' : '后台保留断点重试'}。下方仍为最近一次成功结果。</div>}
    {error && <div className="trend-notice error" role="alert">{error}</div>}
    {report?.half_probes && <HalfProbeList report={report.half_probes} query={query} industries={industries} />}
    {busy && !report ? <div className="trend-placeholder">正在读取已发布盘中观察…</div> : !report?.as_of ? <div className="trend-placeholder">{report?.note || '等待离线采集与扫描完成。'}</div> : <>
      <div className="intraday-scope"><b>观察截止 {String(report.as_of).replace('T', ' ').slice(0, 16)}</b><span>今日已收盘{slots.length}根 60F · 日K背景截至 {String(report.daily_as_of).slice(0, 10)}</span><p>{report.score_scope}。{report.half_hour_version ? '30F 复核对应各自的信号时刻。' : '本轮未记录盘中 30F 复核。'}盘后核定次日候选与仓位。</p></div>
      {report.historical_replay && <p className="trend-notice" role="status">历史重算 <ScreenVersionBadge version={report.strategy_version || report.config?.release_label} />　本轮按当时已收盘的行情重新评分。{report.half_hour_version ? '30F 量价按各信号发生时刻回溯。' : ''}当时尚未发布本版盘后名单，历史跟踪缺少来源。</p>}
      <MarketBreadth value={report.market_breadth} />
      <div className="intraday-filters intraday-search">
        <label htmlFor="intraday-stock-search">查找标的</label>
        <input id="intraday-stock-search" type="search" placeholder="名称 / 代码 / 二级行业" value={query} onChange={(e) => onQueryChange(e.target.value)} />
        <small aria-live="polite">{query.trim()
          ? `量价观察 ${matches.watches?.length || 0} 条 · 底部确认 ${matches.confirmations?.length || 0} 只 · 评分候选 ${matches.candidates.length} 只 · 历史跟踪 ${matches.followup?.length || 0} 只`
          : '搜索本轮量价观察、底部确认、评分候选和历史跟踪'}</small>
      </div>
      <HourlyWatches key={`${report.run_id}:${query.trim().toUpperCase()}`} rows={matches.watches} runId={report.run_id} version={report.hourly_watch_version} industries={industries} scores={scores} searching={Boolean(query.trim())} replay={report.historical_replay} />
      {report.followup_status !== 'source_unavailable' && <IntradayFollowUp rows={matches.followup} industries={industries} searching={Boolean(query.trim())} />}
      <IntradayConfirmations key={`${report.run_id}:${report.created_at}`} rows={matches.confirmations} runId={report.run_id} industries={industries} searching={Boolean(query.trim())} />
      <h3 className="intraday-section-title">盘中观察信号 <ScreenVersionBadge version={report.strategy_version} /></h3>
      <div className="tracking-stats intraday-stats">
        <div><span>采集范围</span><strong>{report.universe}<small>只</small></strong><p>{report.config?.universe_scope === 'sh_sz_non_st' ? '沪深 A 股 · 排除 ST 与退市' : '当前已保存的非ST股票池'}</p></div>
        <div><span>已完成前缀可得</span><strong>{report.collected}<small>只</small></strong><p>{report.collection_failed}只获取不完整，未据此推荐</p></div>
        <div><span>盘中观察候选 · ＞{report.minimum_score}分</span><strong>{candidates.length}<small>只</small></strong><p>{report.pullback_risk_limit_pct != null && report.pullback_risk_limit_pct !== report.max_entry_risk_pct
          ? `结构风险上限 · 趋势回调 ${report.pullback_risk_limit_pct}% / 底部反转 ${report.max_entry_risk_pct}%`
          : report.max_entry_risk_pct != null ? `结构风险上限 ${report.max_entry_risk_pct}%` : '按本轮 60F 结构风险筛选'}</p></div>
        <div><span>今日新达标</span><strong>{candidates.filter((r) => r.new_today).length}<small>只</small></strong><p>包括新结构和本日转入的既有结构</p></div>
      </div>
      <div className="intraday-filters"><select aria-label="盘中机会类型" value={kind} onChange={(e) => setKind(e.target.value)}><option value="">全部机会</option><option value="trend_pullback">趋势回调</option><option value="base_rebound">底部反转</option></select><select aria-label="盘中观察阶段" value={stage} onChange={(e) => setStage(e.target.value)}><option value="">全部观察</option><option value="new">今日新达标</option><option value="continued">其他观察</option></select><span>{rows.length}只 · 免费网页行情快照，非实时推送</span></div>
      <div className="trend-workspace">
        <div className="trend-stock-panel"><div className="trend-list-heading">评分 ＞{report.minimum_score} · 从高到低</div><div className="trend-stock-list">
          {rows.map((r) => <div key={r.ts_code} className={`trend-stock-row ${r.ts_code === code ? 'selected' : ''}`}><button className="trend-stock-select" onClick={() => setCode(r.ts_code)}><span><span className="stock-name-line"><b>{r.name}</b><IndustryLabel code={r.ts_code} industries={industries} /></span><small>{r.ts_code} · {r.board}</small><OpportunityBadge value={r} /><small>{observationLabel(r)}{r.trend60.age_bars != null && ` · 第${r.trend60.age_bars}根`}</small></span><span><b>{r.score.toFixed(2)}<small>/ {report.score_scale || 80}分</small></b><small>风险 {r.risk_pct.toFixed(2)}%</small><IntradayHalfHour value={r.confirmation_30f} /></span></button></div>)}
          {!rows.length && <div className="intraday-empty">没有符合本次条件的观察候选。</div>}
        </div></div>
        <div className="trend-detail-panel">
          {selected ? <><header className="intraday-selected"><div><h3>{selected.name} <small>{selected.ts_code}</small><IndustryLabel code={selected.ts_code} industries={industries} /></h3><p>{selected.parent_trend_label} · {selected.local_trigger_label}</p></div><OpportunityBadge value={selected} /></header>
            <div className="intraday-two-bars">{selected.today_bars.map((r) => <div key={r.bar_end}><span>{r.bar_end.slice(11, 16)} · 已收盘</span><strong className={r.close >= r.open ? 'up' : 'down'}>{r.close.toFixed(2)}</strong><small>开 {r.open.toFixed(2)} · 高 {r.high.toFixed(2)} · 低 {r.low.toFixed(2)}</small></div>)}<div><span>60F结构参考</span><strong>{selected.stop_price.toFixed(2)}</strong><small>风险距离 {selected.risk_pct.toFixed(2)}% · 非成交指令</small></div></div>
            <p className="intraday-reason">{selected.reason}</p>
            <IntradayHalfHour value={selected.confirmation_30f} detail />
            <div className="trend-chart-toolbar"><ChartPeriods value={timeframe} onChange={setTimeframe} periods={['30F', '60F', '1D']} label="盘中图表周期" /><button className="trend-chart-reset" onClick={() => setReset((v) => v + 1)}>查看最近</button><button className="trend-chart-reset" onClick={() => setFocus((v) => v + 1)}>定位结构起点</button><span>拖动平移 · 滚轮缩放 · 触屏双指缩放</span></div>
            <p className="intraday-chart-note">{timeframe === '1D' ? '近5年完整日K背景' : `${timeframe} 截至 ${String(report.as_of).replace('T', ' ').slice(0, 16)}`} · 前复权 · {timeframe === '30F' ? '金色标记对应 60F 结构出现时收盘的第二根半小时线。' : '金色标记对应 60F 结构起点。'}</p>
            <div className="intraday-chart-canvas trend-chart-viewport">
              <TrendChart data={detail?.data || EMPTY} instrumentKey={`${report.run_id}:${code}:${timeframe}`} timeframe={timeframe} config={detail?.config || OBSERVATION} stop={detail ? selected.stop_price : null} stopLabel="60F结构参考" referenceLabel="结构起点" resetView={reset} focusSignal={focus} />
              {!detail && !chartError && <div className="trend-chart-overlay"><span className="trend-chart-spinner" />正在读取本次K线快照…</div>}
              {(chartError || detail?.issue) && <div className="trend-chart-overlay" role="alert">{chartError || detail.issue}<button className="btn ghost" onClick={() => setRevision((v) => v + 1)}>重新读取</button></div>}
            </div>
          </> : <div className="trend-placeholder">选择一只股票，核对已收盘K线与结构。</div>}
        </div>
      </div>
      <p className="intraday-footnote">结果生成于 {String(report.created_at).replace('T', ' ').slice(0, 19)}。此页读取独立离线结果，未替换盘后正式名单；后续实时价格可能已变化，原17点更新与18点邮件仍按完整收盘数据运行。</p>
    </>}
  </section>
}
