import type { IntradayTradeMark } from '@/components/EChartsIntraday'
import { tSignalApi, type TSignalItem } from './api'

/** 最近信号（不带 today=1）共享查询 key：单股分时与多股同列共用同一份缓存，
 *  避免网格和单股各自重复请求；具体展示哪一天由 EChartsIntraday 按图表交易日过滤。 */
export const recentMarksKey = (source: 'real' | 'mock') =>
  ['t-signal', 'signals', 'recent', source, 'all-marks'] as const

export const fetchRecentMarks = (source: 'real' | 'mock') =>
  tSignalApi.recent(300, undefined, false, source)

/** 判断两条信号是否为同一条（与后端信号字段一一对应，避免仅凭 ts 误命中）。 */
export function isSameSignal(a: TSignalItem | null | undefined, b: TSignalItem): boolean {
  return !!a
    && a.symbol === b.symbol
    && a.ts_ms === b.ts_ms
    && a.kind === b.kind
    && a.side === b.side
    && a.price === b.price
}

/** T 信号 → 分时图标记（B/S 散点 + 当前点击信号的高亮/竖线标记）。 */
export function toTradeMark(
  s: TSignalItem,
  activeSignal?: TSignalItem | null,
): IntradayTradeMark | null {
  if (!(s.price > 0)) return null
  return {
    ts_ms: s.ts_ms,
    side: s.side === 'sell' ? 'sell' : 'buy',
    price: s.price,
    // 与后端 HIGH_CONFIDENCE_SCORE / pushworthy 口径一致: 高分或共振为主信号
    high: (s.score ?? 0) >= 75 || (s.kinds?.length ?? 0) >= 2,
    highlighted: isSameSignal(activeSignal, s),
  }
}

/** 单股分时用：取某标的的全部标记，并按 activeSignal 标出当前点击的那条。 */
export function buildTradeMarks(
  items: TSignalItem[] | undefined,
  symbol: string | undefined,
  activeSignal?: TSignalItem | null,
): IntradayTradeMark[] | undefined {
  if (!symbol) return undefined
  const out: IntradayTradeMark[] = []
  for (const s of items ?? []) {
    if (s.symbol !== symbol) continue
    const m = toTradeMark(s, activeSignal)
    if (m) out.push(m)
  }
  return out
}

/** 多股同列用：按标的归组全部标记，并按 activeSignal 标出当前点击的那条。 */
export function buildTradeMarksBySymbol(
  items: TSignalItem[] | undefined,
  activeSignal?: TSignalItem | null,
): Map<string, IntradayTradeMark[]> {
  const map = new Map<string, IntradayTradeMark[]>()
  for (const s of items ?? []) {
    const m = toTradeMark(s, activeSignal)
    if (!m) continue
    const arr = map.get(s.symbol)
    if (arr) arr.push(m)
    else map.set(s.symbol, [m])
  }
  return map
}
