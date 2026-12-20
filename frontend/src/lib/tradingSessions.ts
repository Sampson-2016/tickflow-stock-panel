/**
 * 市场交易时段与分时图 x 轴压缩工具。
 *
 * - A股: 09:30-11:30 / 13:00-15:00 (可选集合竞价 09:15-09:30)
 * - 港股: 09:30-12:00 / 13:00-16:00 (午休仅 1 小时, 收盘 16:00)
 *
 * 分时图 x 轴不按钟面时间铺开, 而按「已交易分钟」压缩——午休/非交易段
 * 不占横向空间 (与东财等主流行情软件一致), 且同一套轴支持 A股/港股。
 */

export type Market = 'CN' | 'HK'

export interface MarketSpec {
  /** 连续交易段 [startMinute, endMinute] (含两端, 钟面分钟 0-1439) */
  segs: Array<[number, number]>
  /** 全日交易分钟总数 (压缩轴 max) */
  total: number
  /** 压缩轴刻度: 压缩分钟位置 → 轴标签 */
  ticks: Record<number, string>
}

/** 类目轴 (非 tick 模式) 的槽位刻度: 槽位序号 → 标签 */
interface CategoryTicks {
  times: string[]
  tickLabels: Record<number, string>
}

function fmt(minOfDay: number): string {
  const h = Math.floor(minOfDay / 60)
  const m = minOfDay % 60
  return `${h}:${String(m).padStart(2, '0')}`
}

function genTimes(segs: Array<[number, number]>): string[] {
  const out: string[] = []
  for (const [s, e] of segs) {
    for (let m = s; m <= e; m++) out.push(fmt(m).padStart(5, '0'))
  }
  return out
}

/** A股常规交易段 09:30-11:30 / 13:00-15:00 */
const CN: MarketSpec = {
  segs: [[570, 690], [780, 900]],
  total: 240,
  ticks: { 0: '9:30', 60: '10:30', 120: '11:30/13:00', 180: '14:00', 240: '15:00' },
}

/** A股含集合竞价 09:15-09:30 */
const CN_CALL: MarketSpec = {
  segs: [[555, 570], [570, 690], [780, 900]],
  total: 255,
  ticks: { 0: '9:15', 15: '9:30', 75: '10:30', 135: '11:30/13:00', 195: '14:00', 255: '15:00' },
}

/** 港股 09:30-12:00 / 13:00-16:00 (开市竞价段不单列) */
const HK: MarketSpec = {
  segs: [[570, 720], [780, 960]],
  total: 330,
  ticks: { 0: '9:30', 60: '10:30', 150: '12:00/13:00', 210: '14:00', 270: '15:00', 330: '16:00' },
}

/** 港股类目轴槽位 (09:30..12:00 共121槽 + 13:00..16:00 共181槽) */
const HK_CATEGORY: CategoryTicks = {
  times: genTimes(HK.segs),
  tickLabels: { 0: '9:30', 60: '10:30', 120: '12:00/13:00', 181: '14:00', 241: '15:00', 301: '16:00' },
}

export function marketOf(symbol?: string | null): Market {
  const s = String(symbol ?? '').trim().toUpperCase()
  if (s.endsWith('.HK')) return 'HK'
  return 'CN'
}

/** 压缩交易分钟轴规格 (tick 模式用)。withCallAuction 仅对 A股生效。 */
export function tickSpec(market: Market, withCallAuction: boolean): MarketSpec {
  if (market === 'CN' && withCallAuction) return CN_CALL
  if (market === 'HK') return HK
  return CN
}

/** 类目轴槽位与刻度 (历史分钟K模式用)。withCallAuction 仅对 A股生效。 */
export function categoryAxis(market: Market, withCallAuction: boolean): CategoryTicks {
  if (market === 'HK') return HK_CATEGORY
  return {
    times: withCallAuction ? genTimes(CN_CALL.segs) : genTimes(CN.segs),
    tickLabels: withCallAuction
      ? { 0: '9:15', 15: '9:30', 75: '10:30', 135: '11:30/13:00', 196: '14:00', 256: '15:00' }
      : { 0: '9:30', 60: '10:30', 120: '11:30/13:00', 181: '14:00', 241: '15:00' },
  }
}

/**
 * 钟面分钟 → 压缩交易分钟。
 * 午休/非交易段折叠到段边界: 开盘前 → 0, 午休 → 上午收盘位置, 收盘后 → total。
 */
export function compressMinute(minOfDay: number, spec: MarketSpec): number {
  if (minOfDay <= spec.segs[0][0]) return 0
  let acc = 0
  for (const [s, e] of spec.segs) {
    if (minOfDay < e) return acc + Math.max(0, minOfDay - s)
    acc += e - s
  }
  return spec.total
}

/** 压缩交易分钟 → 钟面 'H:MM' (十字光标/轴指示标签用)。 */
export function decompressMinute(pos: number, spec: MarketSpec): string {
  const p = Math.max(0, Math.min(spec.total, pos))
  let acc = 0
  for (const [s, e] of spec.segs) {
    const len = e - s
    if (p <= acc + len) return fmt(s + (p - acc))
    acc += len
  }
  return fmt(spec.segs[spec.segs.length - 1][1])
}

/**
 * 分时 datetime（"HH:mm:ssZ"，UTC 时分秒，北京 = UTC+8）→ 北京钟面分钟 0-1439。
 * tick 数据行的 datetime 由前端聚合时写成 UTC 口径（见 StockIntradayChart.aggregateTicksToMinuteRows）。
 */
export function beijingMinutesOfDay(datetime: string): number {
  const m = datetime.match(/^(\d{2}):(\d{2})/)
  if (!m) return 0
  const utc = parseInt(m[1], 10) * 60 + parseInt(m[2], 10)
  return (utc + 480) % 1440
}
