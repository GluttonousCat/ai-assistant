import { opportunityFor } from './opportunities.js'
import { isVisibleVersion, visibleVersion } from './screenVersion.js'

// Only choose incremental updates when historical prices are unchanged.
// A corrected/adjusted historical candle must replace the full series.
const priceFields = ['open', 'high', 'low', 'close', 'volume', 'ma8', 'ma13', 'ma21']
const sameBar = (a, b) => a.time === b.time && priceFields.every((field) => a[field] === b[field])

export function signalMarkers(rows, { dailyEntry = false } = {}) {
  return rows.filter((r) => r.eligible || r.first_watch || r.resume_watch || r.swing_ignition || r.reversal_ignition).map((r) => {
    const resumed = r.setup_phase === 'pullback_resume'
    const confirmed = r.eligible
    const watch = r.resume_watch || r.first_watch
    const background = !confirmed && !watch && !r.reversal_ignition
    const kind = opportunityFor(r)
    const typed = kind.key !== 'unknown' && !background
    const count = Number.isInteger(r.startup_count) && r.startup_count > 0 ? `${resumed ? '再起第' : '第'}${r.startup_count}阳确认` : '趋势确认'
    const stage = confirmed ? dailyEntry ? '日K入场' : count : r.reversal_ignition ? r.context_pattern === 'trend_pullback' ? '局部反转观察' : '观察' : r.resume_watch ? '再起观察' : r.first_watch ? '首阳观察' : '起势背景'
    return {
      time: r.time, position: r.reversal_ignition ? 'aboveBar' : 'belowBar', shape: confirmed ? kind.shape : 'circle',
      color: background ? '#97948c' : typed ? kind.color : confirmed ? '#68bea2' : '#dfb671',
      text: typed ? `${kind.label} · ${stage}` : stage,
    }
  })
}

const replayMarker = (row) => ({
  time: row.time, position: 'belowBar', shape: 'circle', color: '#a4b7bf', text: `复盘 · ${row.replay_watch}`,
})

export function chartMarkers(rows, mode, timeframe, freshReversal, referenceLabel, releaseLabel, showReplayWatches = false) {
  switch (mode) {
    case 'tracking':
      return rows.flatMap((r) => {
        if (timeframe === '30F' && r.probe_label) return [{
          time: r.time, position: 'aboveBar', shape: 'circle', color: '#dfb671', text: r.probe_label,
        }]
        if (r.tracking_signal) return [{
          time: r.time, position: 'aboveBar', shape: 'arrowDown', color: '#dfb671', text: referenceLabel,
        }]
        return showReplayWatches && timeframe === '60F' && r.replay_watch ? [replayMarker(r)] : []
      })
    case 'v4':
    case 'resonance':
    case 'dual_volume': {
      if (timeframe !== '60F') return []
      const current = mode === 'resonance' && isVisibleVersion(releaseLabel)
      const pinned = current ? signalMarkers(rows.filter(row => !row.screen_marks?.length))
        .map((marker) => ({ ...marker, text: `${visibleVersion} · ${marker.text}` })) : []
      const replay = current ? rows.filter((row) => row.replay_watch).map(replayMarker) : []
      const formal = rows.flatMap((row) => (row.screen_marks || []).filter(mark => isVisibleVersion(mark.version)).map(({ stage, family, replay: historical }) => {
        const buy = stage === '回测买入', sell = stage === '回测卖出', entry = stage === '入场候选'
        return { time: row.time, position: buy || entry ? 'belowBar' : 'aboveBar',
          shape: sell ? 'arrowDown' : buy ? 'arrowUp' : entry ? 'square' : 'circle',
          color: sell ? '#ed9d88' : buy || entry ? '#68bea2' : opportunityFor(family).color,
          text: `${visibleVersion}${historical ? '复盘' : buy || sell ? '全池' : '已发布'} · ${opportunityFor(family).label} · ${stage}` }
      }))
      const tracked = rows.filter((r) => r.tracking_signal).map((r) => ({
        time: r.time, position: 'aboveBar', shape: 'circle', color: '#dfb671', text: referenceLabel,
      }))
      return [...pinned, ...formal, ...replay, ...tracked].sort((a, b) => a.time - b.time)
    }
    case 'mtf':
      return timeframe === '1D' || freshReversal ? signalMarkers(rows, { dailyEntry: true }) : []
    case 'early':
    case 'dual':
      return signalMarkers(rows)
    default:
      return []
  }
}

export function chartRows(data) {
  const byTime = new Map()
  for (const item of data || []) {
    const source = String(item.bar_end || '').replace(' ', 'T')
    const time = Date.parse(/(?:Z|[+-]\d{2}:\d{2})$/.test(source) ? source : `${source}+08:00`) / 1000
    if (!Number.isFinite(time) || !['open', 'high', 'low', 'close'].every((key) => Number.isFinite(item[key]) && item[key] > 0)) continue
    byTime.set(time, { ...item, time })
  }
  return [...byTime.values()].sort((a, b) => a.time - b.time)
}

export function seriesUpdate(previous, next) {
  if (!previous.length || next.length < previous.length) return { type: 'replace', from: 0 }
  for (let i = 0; i < previous.length - 1; i++) {
    if (!sameBar(previous[i], next[i])) return { type: 'replace', from: 0 }
  }
  const last = previous.length - 1
  if (previous[last].time !== next[last].time) return { type: 'replace', from: 0 }
  const from = sameBar(previous[last], next[last]) ? previous.length : last
  return { type: from === next.length ? 'none' : 'update', from }
}

export function boundedCache(limit = 20) {
  const values = new Map()
  return {
    get(key) {
      if (!values.has(key)) return undefined
      const value = values.get(key)
      values.delete(key); values.set(key, value)
      return value
    },
    set(key, value) {
      values.delete(key); values.set(key, value)
      if (values.size > limit) values.delete(values.keys().next().value)
    },
  }
}

export function captureView(rows, range) {
  if (!rows.length || !range) return null
  const index = Math.max(0, Math.min(rows.length - 1, Math.floor(range.from)))
  return { range: { ...range }, anchorTime: rows[index].time, anchorIndex: index }
}

export function restoreView(rows, view) {
  if (!view) return null
  const index = rows.findIndex((row) => row.time === view.anchorTime)
  if (index < 0) return null
  const offset = index - view.anchorIndex
  return { from: view.range.from + offset, to: view.range.to + offset }
}

export const isReleaseMode = (mode) => mode === 'resonance' || mode === 'dual_volume' || mode === 'v4'
