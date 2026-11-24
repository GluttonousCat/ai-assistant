export default function MarketBreadth({ value }) {
  if (!value?.day || !value.hour) return null
  const describe = (part) => `上涨 ${(100 * part.advance).toFixed(1)}% · 涨跌幅中位数 ${part.median_pct.toFixed(2)}%`
  return <div className="trend-notice">
    <strong>{value.stress ? '普跌保护已触发' : '非 ST 市场广度'}</strong>
    {'　'}当日 {describe(value.day)}　｜　最近 60F {describe(value.hour)}
    {'　'}（有效 {value.observed_returns.toLocaleString()} 只）
  </div>
}
