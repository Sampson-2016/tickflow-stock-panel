/**
 * 市场交易时段与分时图 x 轴压缩工具。
 *
 * - A股: 09:30-11:30 / 13:00-15:00 (可选集合竞价 09:15-09:30)
 * - 港股: 09:30-12:00 / 13:00-16:00 (午休仅 1 小时, 收盘 16:00)
 *
 * 分时图 x 轴不按钟面时间铺开, 而按「已交易分钟」压缩——午休/非交易段
 * 不占横向空间 (与东财等主流行情软件一致), 且同一套轴支持 A股/港股。
 */

export type Market = 'CN' | 'HK' | 'US'

export interface MarketSpec {
  /** 连续交易段 [startMinute, endMinute] (含两端, 钟面分钟 0-1439) */
  segs: Array<[number, number]>
  /** 全日交易分钟总数 (压缩轴 max) */
  total: number
  /** 压缩轴刻度: 压缩分钟位置 → 轴标签 */
  ticks: Record<number, string>
  /** 美股：输入为美东分钟，按 usStart 日界映射到 0-total 轴（缺省 04:00） */
  useEastern?: boolean
  /** 美股：压缩轴起点（美东分钟，缺省 240 = 04:00） */
  usStart?: number
  /** 美股：刻度/十字光标标签相对美东的北京时间偏移（分钟） */
  labelOffsetMinutes?: number
  /** 美股多日连续轴（全览）：升序交易日列表；提供时轴宽 = days.length × 1440 */
  usDays?: string[]
  /** 美股单时段轴：窗口对应的 session key */
  usSession?: UsSessionKey
}

export type UsSessionKey = 'all' | 'pre' | 'regular' | 'after' | 'overnight'

export const US_SESSION_TABS: Array<{ key: UsSessionKey; label: string }> = [
  { key: 'all', label: '全览' },
  { key: 'pre', label: '盘前' },
  { key: 'regular', label: '盘中' },
  { key: 'after', label: '盘后' },
  { key: 'overnight', label: '夜盘' },
]

const US_SESSION_LABELS: Record<UsSessionKey, string> = {
  all: '全览',
  pre: '盘前',
  regular: '盘中',
  after: '盘后',
  overnight: '夜盘',
}

interface UsSessionDef {
  start: number
  total: number
  tickPositions: number[]
}

const US_SESSION_DEFS: Record<UsSessionKey, UsSessionDef> = {
  all: { start: 240, total: 1440, tickPositions: [0, 330, 720, 960, 1200, 1440] },
  pre: { start: 240, total: 330, tickPositions: [0, 90, 180, 270, 330] },
  regular: { start: 570, total: 390, tickPositions: [0, 60, 150, 240, 330, 390] },
  after: { start: 960, total: 240, tickPositions: [0, 60, 120, 180, 240] },
  overnight: { start: 1200, total: 480, tickPositions: [0, 120, 240, 360, 480] },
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

const ET_MINUTE_FMT = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})
const CN_MINUTE_FMT = new Intl.DateTimeFormat('en-US', {
  timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})

function tzMinutes(tsMs: number, fmt: Intl.DateTimeFormat): number {
  const parts = fmt.formatToParts(new Date(tsMs))
  const h = Number(parts.find((p) => p.type === 'hour')?.value ?? 0) % 24
  const m = Number(parts.find((p) => p.type === 'minute')?.value ?? 0)
  return h * 60 + m
}

/** epoch ms → 美东钟面分钟 0-1439（自动处理夏令时） */
export function etMinutesOfTs(tsMs: number): number {
  return tzMinutes(tsMs, ET_MINUTE_FMT)
}

/** epoch ms → 美东 'HH:MM' 标签 */
export function etTimeLabelOfTs(tsMs: number): string {
  return fmt(etMinutesOfTs(tsMs))
}

const ET_DATE_PARTS_FMT = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
})
const CN_DATE_PARTS_FMT = new Intl.DateTimeFormat('en-US', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
})

function isoDateFromParts(tsMs: number, fmt: Intl.DateTimeFormat): string {
  const parts = fmt.formatToParts(new Date(tsMs))
  const y = parts.find((p) => p.type === 'year')?.value ?? '1970'
  const m = parts.find((p) => p.type === 'month')?.value ?? '01'
  const d = parts.find((p) => p.type === 'day')?.value ?? '01'
  return `${y}-${m}-${d}`
}

/**
 * epoch ms → 美股交易日 'YYYY-MM-DD'（美东 04:00 日界）。
 * 与后端 app.markets.us_trade_date 同口径：ET-4h 后的日期。
 * 不能直接用 ET 自然日 —— 北京 17:00 前的夜盘 + 次日盘前归属同一交易日。
 */
export function usTradeDateOfTs(tsMs: number): string {
  return isoDateFromParts(tsMs - 4 * 3600 * 1000, ET_DATE_PARTS_FMT)
}

/** epoch ms → 北京自然日 'YYYY-MM-DD'（A股/港股交易日） */
export function cnTradeDateOfTs(tsMs: number): string {
  return isoDateFromParts(tsMs, CN_DATE_PARTS_FMT)
}

/** 按市场口径取交易日字符串 */
export function tradeDateOfTs(tsMs: number, market: Market): string {
  return market === 'US' ? usTradeDateOfTs(tsMs) : cnTradeDateOfTs(tsMs)
}

/** 'YYYY-MM-DD' → 'MM/DD'（轴刻度日期前缀） */
export function mmddOfDate(d: string): string {
  const m = d.match(/^\d{4}-(\d{2})-(\d{2})/)
  return m ? `${m[1]}/${m[2]}` : d
}

function usSessionKeyOfMinutes(m: number): Exclude<UsSessionKey, 'all'> {
  if (m >= 240 && m < 570) return 'pre'
  if (m >= 570 && m <= 960) return 'regular'
  if (m > 960 && m < 1200) return 'after'
  return 'overnight'
}

/** epoch ms → 美股所处时段 key（美东 04:00 日界）。 */
export function usSessionOfTs(tsMs: number): UsSessionKey {
  return usSessionKeyOfMinutes(etMinutesOfTs(tsMs))
}

/** epoch ms → 美股所处时段名称（美东 04:00 日界：盘前/盘中/盘后/夜盘）。 */
export function usSessionLabelOfTs(tsMs: number): string {
  return US_SESSION_LABELS[usSessionKeyOfMinutes(etMinutesOfTs(tsMs))]
}

/** epoch ms 是否属于指定美股时段（all 恒为 true）。 */
export function usSessionContains(tsMs: number, session: UsSessionKey): boolean {
  return session === 'all' || usSessionOfTs(tsMs) === session
}

/** 美股交易日内的相对分钟（0 = 美东 04:00 日界，0..1439）。 */
export function usRelMinuteOfTs(tsMs: number): number {
  return (etMinutesOfTs(tsMs) - 240 + 1440) % 1440
}

export interface UsBucket {
  /** 所属美股交易日（ET 04:00 日界，'YYYY-MM-DD'） */
  tradeDate: string
  /** 所属时段（一个交易日的四个时段各出现一次，夜盘 20:00→次日 04:00 同属一个交易日） */
  session: Exclude<UsSessionKey, 'all'>
}

/** epoch ms → (交易日, 时段)。全览多日轴与单时段「最近一段」过滤共用同一口径。 */
export function usBucketOfTs(tsMs: number): UsBucket {
  return {
    tradeDate: usTradeDateOfTs(tsMs),
    session: usSessionKeyOfMinutes(etMinutesOfTs(tsMs)),
  }
}

/** 美股分时轴：
 *  - 单日全览/单时段：覆盖 24h（或单独打开某个时段），刻度双行显示北京/美东时间；
 *  - 多日全览（usDays 非空）：每一天占 1440 个压缩分钟，升序交易日连续拼接，
 *    刻度首行在盘前起点带 MM/DD 日期前缀。
 *  偏移量按 tsMs 当天计算，自动跟随夏令时/冬令时。 */
function usSpec(tsMs: number, session: UsSessionKey = 'all', usDays?: string[]): MarketSpec {
  const offset = (tzMinutes(tsMs, CN_MINUTE_FMT) - tzMinutes(tsMs, ET_MINUTE_FMT) + 1440) % 1440
  if (session === 'all' && usDays && usDays.length > 0) {
    const n = usDays.length
    const ticks: Record<number, string> = {}
    for (let i = 0; i < n; i++) {
      const base = i * 1440
      const dateLabel = mmddOfDate(usDays[i])
      // 每交易日 4 个关键刻度：盘前开(04:00) / 盘中开(09:30) / 盘中收(16:00) / 夜盘开(20:00)
      const marks: Array<[number, boolean]> = [[0, true], [330, true], [720, false], [960, false]]
      for (const [rel, withDate] of marks) {
        const et = (240 + rel) % 1440
        const bj = fmt((et + offset) % 1440)
        ticks[base + rel] = `${withDate ? dateLabel + ' ' : ''}${bj}\n${fmt(et)} ET`
      }
    }
    const endEt = 240
    ticks[n * 1440] = `${fmt((endEt + offset) % 1440)}\n${fmt(endEt)} ET`
    return {
      segs: [[240, 1440], [0, 240]],
      total: n * 1440,
      ticks,
      useEastern: true,
      usStart: 240,
      labelOffsetMinutes: offset,
      usDays,
      usSession: 'all',
    }
  }
  const def = US_SESSION_DEFS[session]
  const ticks: Record<number, string> = {}
  for (const pos of def.tickPositions) {
    const et = (def.start + pos) % 1440
    ticks[pos] = `${fmt((et + offset) % 1440)}\n${fmt(et)} ET`
  }
  const end = def.start + def.total
  const segs: Array<[number, number]> = end <= 1440
    ? [[def.start, end]]
    : [[def.start, 1440], [0, end - 1440]]
  return {
    segs,
    total: def.total,
    ticks,
    useEastern: true,
    usStart: def.start,
    labelOffsetMinutes: offset,
    usSession: session,
  }
}

export function marketOf(symbol?: string | null): Market {
  const s = String(symbol ?? '').trim().toUpperCase()
  if (s.endsWith('.HK')) return 'HK'
  if (s.endsWith('.US')) return 'US'
  return 'CN'
}

/** 压缩交易分钟轴规格 (tick 模式用)。withCallAuction 仅对 A股生效。 */
export function tickSpec(
  market: Market,
  withCallAuction: boolean,
  tsMs?: number,
  usSession: UsSessionKey = 'all',
  usDays?: string[],
): MarketSpec {
  if (market === 'US') return usSpec(tsMs ?? Date.now(), usSession, usDays)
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
  if (spec.useEastern) {
    const start = spec.usStart ?? 240
    return ((minOfDay - start) % 1440 + 1440) % 1440
  }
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
  if (spec.useEastern) {
    if (spec.usDays && spec.usDays.length > 0) {
      const n = spec.usDays.length
      let idx = Math.floor(p / 1440)
      let rel = p - idx * 1440
      if (idx >= n) { idx = n - 1; rel = 1439 }
      const et = (240 + rel) % 1440
      const bj = fmt((et + (spec.labelOffsetMinutes ?? 0)) % 1440)
      return `${mmddOfDate(spec.usDays[idx])} ${bj} 北京 / ${fmt(et)} ET`
    }
    const start = spec.usStart ?? 240
    const etAbs = (start + p) % 1440
    const bj = fmt((etAbs + (spec.labelOffsetMinutes ?? 0)) % 1440)
    return `${bj} 北京 / ${fmt(etAbs)} ET`
  }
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
