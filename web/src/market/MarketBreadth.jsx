export default function MarketBreadth({ value }) {
  if (!value?.day || !value.hour) return null
  const describe = (part) => `上涨 ${(100 * part.advance).toFixed(1)}% · 涨跌幅中位数 ${part.median_pct.toFixed(2)}%`
  const boards = { '000001.SH': '上证指数', '399001.SZ': '深证成指', '399006.SZ': '创业板指', '000688.SH': '科创50' }
  const divergence = Object.entries(value.boards || {}).filter(([, stats]) => stats.divergence)
  return <div className="trend-notice">
    <strong>{value.stress ? `暂停新仓 · ${value.stress_reason || '普跌保护'}` : '非 ST 市场广度'}</strong>
    {'　'}当日 {describe(value.day)}　｜　最近 60F {describe(value.hour)}
    {'　'}（有效 {value.observed_returns.toLocaleString()} 只）
    {value.sectors && <div>上涨行业占比　当日 {(100 * value.sectors.day).toFixed(0)}% · 最近 60F {(100 * value.sectors.hour).toFixed(0)}%（{value.sectors.count} 个二级行业，按行业内涨跌幅中位数）</div>}
    {divergence.map(([key, stats]) => <div key={key}>{boards[key] || key} {stats.index_pct.toFixed(2)}% · 对应市场仅 {(100 * stats.day.advance).toFixed(0)}% 个股上涨，中位数 {stats.day.median_pct.toFixed(2)}%</div>)}
  </div>
}
