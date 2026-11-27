export const MIN_DISPLAY_SCORE = 72

export const meetsDisplayScore = (stock) => stock.score != null && Number.isFinite(Number(stock.score)) && Number(stock.score) >= MIN_DISPLAY_SCORE

export const stockSearchText = (stock, industries) => `${stock.ts_code}${stock.name}${industries?.[stock.ts_code] || ''}`.toUpperCase()

export function searchStockRows(rows, query, industries) {
  const term = query.trim().toUpperCase()
  return term ? rows?.filter((row) => stockSearchText(row, industries).includes(term)) : rows
}

export function compareStockScores(a, b) {
  const score = (value) => value != null && Number.isFinite(Number(value)) ? Number(value) : -Infinity
  const left = score(a.score)
  const right = score(b.score)
  return left === right ? a.ts_code.localeCompare(b.ts_code) : left > right ? -1 : 1
}
