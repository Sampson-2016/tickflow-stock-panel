// 分时决策 API 类型 re-export — 二开模块通过 lib/api.ts 复用项目统一入口。
import { api } from '@/lib/api'

export type TSignalConfig = Awaited<ReturnType<typeof api.tSignalGetConfig>>
export type SymbolOverride = TSignalConfig['symbol_overrides'][string]
export type TSignalStatus = Awaited<ReturnType<typeof api.tSignalStatus>>
export type TSignalItem = Awaited<ReturnType<typeof api.tSignalRecent>>['items'][number]
export type TSignalKind = TSignalItem['kind']
export type TSignalDailyRegime = Awaited<ReturnType<typeof api.tSignalDailyRegime>>

export type PositionTItem = Awaited<ReturnType<typeof api.tSignalListPositions>>['items'][number]
export type IntradayBar = Awaited<ReturnType<typeof api.tSignalIntraday>>['bars'][number]
export type TSignalStatItem = Awaited<ReturnType<typeof api.tSignalStats>>['items'][number]

export const tSignalApi = {
  status: api.tSignalStatus,
  start: api.tSignalStart,
  stop: api.tSignalStop,
  getConfig: api.tSignalGetConfig,
  putConfig: api.tSignalPutConfig as (patch: Partial<TSignalConfig>) => Promise<TSignalConfig>,
  resetConfig: api.tSignalResetConfig as () => Promise<TSignalConfig>,
  putPositionConfig: api.tSignalPutPositionConfig as (
    symbol: string,
    override: SymbolOverride,
  ) => Promise<TSignalConfig>,
  recent: api.tSignalRecent,
  stats: api.tSignalStats,
  listPositions: api.tSignalListPositions,
  addPosition: api.tSignalAddPosition,
  removePosition: api.tSignalRemovePosition,
  reorderPositions: api.tSignalReorderPositions,
  setPositionEnabled: api.tSignalSetPositionEnabled,
  getGridPresets: api.tSignalGetGridPresets,
  putGridPresets: api.tSignalPutGridPresets,
  iopv: api.tSignalIopv,
  cycle: api.tSignalCycle,
  replay: api.tSignalVwapReplay,
  intraday: api.tSignalIntraday,
  kospiIntraday: api.tSignalKospiIntraday,
  dailyRegime: api.tSignalDailyRegime,
  positionSignals: api.tSignalPositionSignals,
}

export const T_SIGNAL_KIND_LABELS: Record<TSignalKind, string> = {
  price_change: '涨跌幅阈值',
  volume_surge: '量比异动',
  big_order_imbalance: '买卖盘失衡',
  vwap_z: 'VWAP标准化回归',
  vwap_pullback: 'VWAP顺势回踩',
  vwap_revert: 'VWAP均价回归',
  rsi_extreme: 'RSI极值反转',
  range_break: '分时区间突破',
  grid: '日内网格',
  boll_revert: '布林带回归',
  opening_range_break: '开盘区间突破',
  day_extreme: '日内高低点',
  volume_divergence: '量价背离',
}

// 视觉规则 (颜色 / 图标 / side): 单一事实源
export interface SignalVisual {
  color: string        // 红/黄/蓝/紫
  bgColor: string      // 卡片背景
  hint: 'buy' | 'sell' | 'info'  // 详情页综合倾向 (空 volume/big_order 是 info)
}

export const T_SIGNAL_VISUAL: Record<TSignalKind, SignalVisual> = {
  price_change: {
    color: 'text-bull',       // 涨红
    bgColor: 'bg-bull/10',
    hint: 'buy',              // 上涨 → 买入提示 (用户预期: 跟涨加仓 / 减仓兑现)
  },
  volume_surge: {
    color: 'text-amber-500',
    bgColor: 'bg-amber-500/10',
    hint: 'info',
  },
  big_order_imbalance: {
    color: 'text-accent',
    bgColor: 'bg-accent/10',
    hint: 'info',             // 实际方向 (买/卖) 在 detail 文案里, 这里仅做视觉
  },
  vwap_z: { color: 'text-purple-500', bgColor: 'bg-purple-500/10', hint: 'info' },
  vwap_pullback: { color: 'text-cyan-500', bgColor: 'bg-cyan-500/10', hint: 'info' },
  vwap_revert: {
    color: 'text-purple-500', // 均价回归紫
    bgColor: 'bg-purple-500/10',
    hint: 'info',             // 实际方向 (买/卖) 由 side 决定
  },
  rsi_extreme: {
    color: 'text-cyan-500',   // RSI 极值青
    bgColor: 'bg-cyan-500/10',
    hint: 'info',             // 实际方向 (买/卖) 由 side 决定
  },
  range_break: {
    color: 'text-up',         // 突破顺势红
    bgColor: 'bg-up/10',
    hint: 'info',             // 实际方向 (买/卖) 由 side 决定
  },
  grid: {
    color: 'text-emerald-500',
    bgColor: 'bg-emerald-500/10',
    hint: 'info',
  },
  boll_revert: {
    color: 'text-violet-500',
    bgColor: 'bg-violet-500/10',
    hint: 'info',
  },
  opening_range_break: {
    color: 'text-orange-500',
    bgColor: 'bg-orange-500/10',
    hint: 'info',
  },
  day_extreme: {
    color: 'text-sky-500',
    bgColor: 'bg-sky-500/10',
    hint: 'info',
  },
  volume_divergence: {
    color: 'text-pink-500',
    bgColor: 'bg-pink-500/10',
    hint: 'info',
  },
}