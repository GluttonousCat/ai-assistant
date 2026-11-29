const LABELS = {
  follow_through: '后半小时续涨',
  quiet_hold: '缩量守稳',
  supply_pressure: '放量收弱',
  unconfirmed: '量价未确认',
  missing_pair: '缺少半小时线',
  pair_mismatch: '量价对账不符',
  insufficient_history: '历史量比不足',
}

export default function IntradayHalfHour({ value, detail = false }) {
  if (!value) return detail ? <p className="intraday-half-detail">本轮未记录 30F 复核</p> : null
  const badge = <span className="intraday-half-badge" data-status={value.status}>30F · {LABELS[value.status] || '状态待核验'}</span>
  if (!detail) return badge
  return <div className="intraday-half-detail">
    {badge}
    {value.bar_end && <time dateTime={value.bar_end}>{value.bar_end.replace('T', ' ').slice(5, 16)} 信号收盘</time>}
    {Number.isFinite(value.effort_first_30f) && <span>前半小时量比 {value.effort_first_30f.toFixed(2)}×</span>}
    {Number.isFinite(value.effort_second_30f) && <span>后半小时量比 {value.effort_second_30f.toFixed(2)}×</span>}
  </div>
}
