// Rejected experiments remain manually reviewable, but cannot become defaults.
export function preferredRun(items) {
  const allowed = items.filter((r) => !r.diagnostics?.superseded && r.diagnostics?.eligible_for_default !== false && r.diagnostics?.research_status !== 'rejected')
  return allowed.find((r) => r.diagnostics?.research_selected && r.strategy_id?.startsWith('swing_'))
    || allowed.find((r) => r.strategy_id === 'mtf_reversal_v6' && r.diagnostics?.exit_profile === 'structure_2r' && r.universe_mode === 'fixed_snapshot')
    || allowed.find((r) => r.strategy_id === 'mtf_dual_v5' && r.universe_mode === 'fixed_snapshot')
    || allowed[0]
}

export function marketPolicyText(policy) {
  if (!policy) return ''
  const modes = { none: '保留60F个股机会', any_fast: '至少一指数短线修复', any_trend: '至少一指数趋势修复',
    both_trend: '两指数趋势修复', avoid_both_down: '两指数同时走弱则暂停', daily_trend: '至少一指数日级环境修复' }
  return `参考沪深300与中证1000：${modes[policy.entry_mode] || policy.entry_mode}；${policy.relative_filter ? '要求个股近期表现强于按历史波动估计的大盘影响；' : ''}${policy.guard_adds ? '市场共跌时暂停加仓；' : ''}${policy.soft_grace_days ? '市场共跌且个股相对抗跌时，软结构离场最多多观察一个交易日，每个持仓周期一次；' : ''}原价格止损、失败反弹和持仓超时照常处理，缺少指数数据不放宽离场。`
}
