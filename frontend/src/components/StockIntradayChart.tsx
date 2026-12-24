import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'
import { api, type MinuteKlineRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { EChartsIntraday, type IntradayTradeMark } from '@/components/EChartsIntraday'
import { inferPriceDecimals } from '@/lib/intraday-chart'
import { marketOf, usSessionOfTs } from '@/lib/tradingSessions'

interface Props {
  symbol: string
  date: string | null
  height?: number
  /** 标的中文名（透传图表用于 ST 等涨跌停幅度识别） */
  name?: string
  prevClose?: number
  className?: string
  onPriceHover?: (price: number | null) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  currentPrice?: number
  priceLines?: { value: number; label?: string; color?: string }[]
  /** T 信号 B/S 标记 (透传给 EChartsIntraday 主图散点)。 */
  tradeMarks?: IntradayTradeMark[]
  /** 自动刷新间隔(ms)。undefined/0/false = 不轮询(默认)。个股对话框盘中实时刷新时传入。 */
  refetchIntervalMs?: number | false
  /**
   * 实时分时数据来源：
   * - "mock" / "real"：走 /free-realtime/intraday 接口，取 RealtimeStore 落盘的 tick，
   *   同分钟去重聚合，按 refetchIntervalMs 周期性 refetch 增量 tick。
   *   已发生 tick 不会再变（store 同分钟 keep=last，且过去分钟的不会重写）。
   * - undefined：默认走 klineMinute 落库分钟K（原有逻辑）。
   */
  intradayKind?: 'mock' | 'real'
  /** 紧凑模式（多股同列格子用）：隐藏模拟数据徽标与图表内头部信息条，高度全给画布 */
  compact?: boolean
}

/** 把 RealtimeStore 的 tick 行（last_price + ts_ms）按分钟聚合成 MinuteKlineRow。
 *
 * - 分钟内第一个/最后一个 tick → open/close，分钟内极值 → high/low
 * - 成交量/成交额口径自动判别：真实源（新浪/腾讯/东财快照）的 volume/amount
 *   是「当日累计值」，mock 是「单 tick 增量」。整日 volume 单调不减 → 累计口径，
 *   按 tick 差值折算分钟增量；否则直接求和。保证两种数据源的分钟量柱口径一致
 *   （专业软件的分钟成交量），同时分时均价线（Σamount ÷ Σvolume股）可真实计算
 * - 只输出当前已发生的分钟点（不会铺满全日）→ 体现"按频率逐步生成"
 */
export function aggregateTicksToMinuteRows(
  ticks: Array<Record<string, unknown>>,
  opts?: {
    /** 累计口径下，每个交易日首条 tick 只作为基准点、不计入首分钟增量。
     *  美股盘前/夜盘快照的累计量额常是上一交易日遗留值（来源不提供盘前量），
     *  若当增量会把整日累计量塞进第一根柱子，撑爆量轴且后续柱子全为 0。 */
    skipInitialCumulative?: boolean
  },
): MinuteKlineRow[] {
  const sorted = ticks
    .map((t) => ({
      tsMs: Number(t.ts_ms ?? 0),
      price: Number(t.last_price ?? 0),
      volume: Number(t.volume ?? 0),
      amount: Number(t.amount ?? 0),
      tradeDate: String(t.trade_date ?? ''),
      source: String(t.source ?? ''),
    }))
    .filter((t) => t.tsMs > 0 && t.price > 0)
    .sort((a, b) => a.tsMs - b.tsMs)
  if (!sorted.length) return []
  // 累计口径判别：快照累计值单调不减；多日数据每个交易日会归零一次，
  // 故用「单调步占比」判定（允许极小回落抖动，如 283848.0→283847.96；
  // 随机增量口径约一半步为负，比例远低于阈值）。
  let monoSteps = 0
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i].volume >= sorted[i - 1].volume * 0.995) monoSteps++
  }
  // 美股（skipInitialCumulative）免费源快照恒为当日累计口径（含盘前遗留值），
  // 直接按累计处理，避免夜盘/盘前刚开始只有少量 tick 时误判为随机增量
  const skipInitial = !!opts?.skipInitialCumulative
  const cumulative =
    skipInitial || (sorted.length >= 5 && monoSteps / (sorted.length - 1) >= 0.85)
  interface MinuteAcc {
    open: number
    close: number
    high: number
    low: number
    volume: number
    amount: number
    tsMs: number
  }
  // 按 epoch 分钟分桶（不能按 UTC HH:mm 字符串：多日连续数据里不同日的同一钟点会撞键）
  const byMinute = new Map<number, MinuteAcc>()
  // 累计口径下求增量：同一天内只接受非负差分；不同行情源（新浪/腾讯）四舍五入
  // 会有极小回落（如 283848.0→283847.96），此时增量记 0 且不回退基准，否则会把
  // 整笔累计量额当成单分钟增量，撑爆量柱并把均价线拉飞；累计值腰斩以上（或
  // trade_date 变化）才视为跨交易日归零重算。
  let prevVol = 0
  let prevAmt = 0
  let prevDate = ''
  let initialized = false
  for (const t of sorted) {
    const minuteEpoch = Math.floor(t.tsMs / 60000)
    let volDelta: number
    let amtDelta: number
    if (!cumulative) {
      volDelta = t.volume
      amtDelta = t.amount
    } else if (!initialized) {
      // 数据集首条 tick：skipInitial 时仅作累计基准（首分钟增量记 0）；
      // 例外：开盘前缀由后端 backfill 补齐时，首条就是开盘分钟的真实累计
      // （不含盘前遗留量），应完整计入首分钟，否则会缺开盘第一根量柱。
      // 否则保留原有口径（A股集合竞价首条累计量计入首分钟）
      const countFirst = !skipInitial || sorted[0].source === 'backfill'
      volDelta = countFirst ? t.volume : 0
      amtDelta = countFirst ? t.amount : 0
      prevVol = t.volume
      prevAmt = t.amount
      prevDate = t.tradeDate
      initialized = true
    } else {
      const newDay = prevDate !== '' && t.tradeDate !== '' && t.tradeDate !== prevDate
      if (newDay) {
        // 新交易日：累计值从 0 重新计起；美股首条同样是遗留累计值，仅作基准
        // （若该日开盘前缀是 backfill 行则不含遗留量，照常计入首分钟）
        const countFirst = !skipInitial || t.source === 'backfill'
        volDelta = countFirst ? t.volume : 0
        amtDelta = countFirst ? t.amount : 0
        prevVol = t.volume
        prevAmt = t.amount
        prevDate = t.tradeDate || prevDate
      } else if (prevVol > 0 && t.volume < prevVol * 0.5) {
        // 同日累计值腰斩：盘中归零重算（如美股盘前遗留量 → 开盘真实累计）
        volDelta = t.volume
        amtDelta = t.amount
        prevVol = t.volume
        prevAmt = t.amount
        if (t.tradeDate) prevDate = t.tradeDate
      } else {
        if (t.volume >= prevVol) {
          volDelta = t.volume - prevVol
          prevVol = t.volume
        } else {
          volDelta = 0
        }
        // 成交量未增时忽略成交额波动：行情源累计额偶有独立进位（如 2005055 手不变
        // 而 amount 多出十几万），若计入会让均价（Σ额/Σ量）被无成交的额拉飞
        if (volDelta > 0 && t.amount >= prevAmt) {
          amtDelta = t.amount - prevAmt
          prevAmt = t.amount
        } else if (t.amount >= prevAmt) {
          amtDelta = 0
          prevAmt = t.amount
        } else {
          amtDelta = 0
        }
        if (t.tradeDate) prevDate = t.tradeDate
      }
    }
    let acc = byMinute.get(minuteEpoch)
    if (!acc) {
      acc = { open: t.price, close: t.price, high: t.price, low: t.price, volume: 0, amount: 0, tsMs: t.tsMs }
      byMinute.set(minuteEpoch, acc)
    }
    acc.tsMs = t.tsMs
    acc.close = t.price
    if (t.price > acc.high) acc.high = t.price
    if (t.price < acc.low) acc.low = t.price
    acc.volume += volDelta
    acc.amount += amtDelta
  }
  const priceDecimals = inferPriceDecimals(sorted.map((t) => t.price))
  const rows: MinuteKlineRow[] = []
  // 按 epoch 分钟升序（跨 UTC 日界/跨日连续数据都天然有序）
  for (const [minuteEpoch, acc] of Array.from(byMinute.entries()).sort((a, b) => a[0] - b[0])) {
    const d = new Date(minuteEpoch * 60000)
    const key = `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`
    rows.push({
      datetime: `${key}:00Z`,
      open: Number(acc.open.toFixed(priceDecimals)),
      high: Number(acc.high.toFixed(priceDecimals)),
      low: Number(acc.low.toFixed(priceDecimals)),
      close: Number(acc.close.toFixed(priceDecimals)),
      volume: Math.max(0, Math.round(acc.volume * 100) / 100),
      amount: Math.max(0, Math.round(acc.amount)),
      ts_ms: acc.tsMs,
    })
  }
  return rows
}

export function StockIntradayChart({
  symbol,
  date,
  height = 520,
  name,
  prevClose,
  className,
  onPriceHover,
  onPriceDoubleClick,
  currentPrice,
  priceLines,
  tradeMarks,
  refetchIntervalMs,
  intradayKind,
  compact = false,
}: Props) {
  const qc = useQueryClient()
  const [minuteDismissed, setMinuteDismissed] = useState(false)

  // intradayKind 提供 → 走 RealtimeStore.tick 路径；否则走 klineMinute（落库分钟K）
  const useTickPath = !!intradayKind && !!symbol && !!date
  // 美股 tick 路径一次取最近 2 个有数据的交易日：全览拼多日连续轴，
  // 单个时段（盘前/盘中/盘后/夜盘）取最近一段（今天还没开盘时回退到上一交易日同段）。
  const market = marketOf(symbol)
  const intradayDays = market === 'US' ? 2 : 1

  const tickQ = useQuery({
    queryKey: ['free-realtime', 'intraday', symbol, intradayKind ?? '', intradayDays] as const,
    queryFn: () => api.freeRealtimeIntraday(symbol, intradayKind as 'mock' | 'real', intradayDays),
    enabled: useTickPath,
    refetchInterval: refetchIntervalMs,
  })

  const minute = useQuery({
    queryKey: QK.klineMinute(symbol, date ?? ''),
    queryFn: () => api.klineMinute(symbol, date ?? undefined),
    enabled: !!symbol && !!date && !useTickPath,
    refetchInterval: refetchIntervalMs,
  })

  // tick 路径下：把 RealtimeStore tick 聚合成分钟K行（与后端同分钟去重口径一致）。
  // 注意：useMemo 必须在组件顶层调用，不能放在 `if (useTickPath)` 块内（违反 Hooks 规则），
  // 否则条件切换时 React hook 调用顺序错乱，会导致 tickRows 不更新或走错分支。
  const ticks = useMemo(() => {
    const rows = (tickQ.data?.rows ?? []) as Array<Record<string, unknown>>
    // mock 保留完整回放时间轴；美股为多时段全天交易，不做钟面过滤
    if (intradayKind !== 'real' || market === 'US') return rows
    // 真实分时只保留连续交易时段内的 tick：
    //  - A股：09:25（集合竞价最终价）~ 11:30、13:00 ~ 15:00；09:15-09:24 虚拟
    //    匹配价在免费源偶尔瞬时跳变，从 09:25 开始展示；
    //  - 港股：09:30 ~ 12:00、13:00 ~ 16:00。
    // 非交易时段（含午休）的快照是同一累计值的重复/上一交易日收盘值（昨收也是
    // 旧的），混入聚合会放大分钟量额、让均价线（黄线）失真。
    const windows: Array<[number, number]> = market === 'HK'
      ? [[9 * 60 + 30, 12 * 60], [13 * 60, 16 * 60]]
      : [[9 * 60 + 25, 11 * 60 + 30], [13 * 60, 15 * 60]]
    return rows.filter((t) => {
      const tsMs = Number(t.ts_ms ?? 0)
      if (!(tsMs > 0)) return true
      const d = new Date(tsMs)
      const minutes = ((d.getUTCHours() + 8) % 24) * 60 + d.getUTCMinutes()
      return windows.some(([startMin, endMin]) => minutes >= startMin && minutes <= endMin)
    })
  }, [tickQ.data, intradayKind, symbol, market])
  const tickRows = useMemo(() => {
    const rows = aggregateTicksToMinuteRows(ticks, { skipInitialCumulative: market === 'US' })
    if (market !== 'US' || intradayKind !== 'real') return rows
    // 美股盘前/夜盘：免费快照的累计量额是上一交易日遗留值（不随盘前成交变化），
    // 分钟增量不可信 → 清零量额仅保留价格，前端用快照价算术均值近似均价线
    return rows.map((r) => {
      if (typeof r.ts_ms !== 'number' || !Number.isFinite(r.ts_ms)) return r
      const s = usSessionOfTs(r.ts_ms)
      return s === 'pre' || s === 'overnight' ? { ...r, volume: 0, amount: 0 } : r
    })
  }, [ticks, market, intradayKind])

  const fetchMinute = useMutation({
    mutationFn: () => api.syncMinuteSingle(symbol),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['kline-minute', symbol] })
      qc.invalidateQueries({ queryKey: QK.klineMinute(symbol, date ?? '') })
      setMinuteDismissed(false)
    },
  })

  useEffect(() => {
    setMinuteDismissed(false)
    onPriceHover?.(null)
  }, [date, onPriceHover])

  if (!symbol || !date) return null

  // tick 路径渲染：只展示当前已发生的 tick，曲线随时间推进延伸
  if (useTickPath) {
    const isMock = intradayKind === 'mock'
    // 昨收基线（tick 路径）：优先用 tick 行自带的 prev_close（实时快照权威值），
    // 调用方传入的 prevClose（StockPanel 取自本地日K，可能滞后）仅作回退。
    // 之前反向优先级导致本地日K未更新时基线过期，出现如 -0.86% 的错误百分比。
    // 多日数据时取最新一段的昨收（从后往前找）：美股全览轴含前一日行情，
    // 用前一日的昨收会让当日涨跌幅/基准线整体偏移。
    const tickPrevClose = (() => {
      for (let i = ticks.length - 1; i >= 0; i--) {
        const v = Number(ticks[i].prev_close ?? 0)
        if (v > 0 && Number.isFinite(v)) return v
      }
      return prevClose
    })()
    return (
      <div className={className} style={{ height, flexShrink: 0 }}>
        {isMock && !compact && (
          <div className="mb-1 inline-flex items-center gap-1 rounded bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400">
            <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
            模拟数据（按频率生成）
          </div>
        )}
        {tickQ.isLoading && <div className="text-xs text-muted py-2">分时加载中…</div>}
        {!tickQ.isLoading && tickRows.length === 0 && (
          <div className="flex flex-col items-center justify-center h-full gap-2 text-xs text-muted">
            <span>暂无 tick 数据</span>
            <span className="text-[10px] opacity-70">
              {isMock ? '启动测试页 mock 循环后将按频率生成' : '盘中新加股票无法补抓此前数据'}
            </span>
          </div>
        )}
        {tickRows.length > 0 && (
          <EChartsIntraday
            data={tickRows}
            height={compact ? height : (isMock ? height - 22 : height)}
            prevClose={tickPrevClose}
            // 表头日期用后端实际返回的数据日期 (mock 回放日 ≠ 今日时,
            // /intraday 已回退到回放日, 响应 date 字段才是真实口径)
            date={(typeof tickQ.data?.date === 'string' && tickQ.data.date) || date}
            symbol={symbol}
            name={name}
            onPriceHover={onPriceHover}
            onPriceDoubleClick={onPriceDoubleClick}
            currentPrice={currentPrice}
            priceLines={priceLines}
            tradeMarks={tradeMarks}
            tickMode
            compact={compact}
          />
        )}
      </div>
    )
  }

  const minuteRows: MinuteKlineRow[] = minute.data?.rows ?? []
  const sourceIsNone = minute.data?.source === 'none'
  const isIndex = minute.data?.asset_type === 'index'

  return (
    <div className={className} style={{ height, flexShrink: 0 }}>
      {minute.isLoading && <div className="text-xs text-muted py-2">分时加载中…</div>}
      {!minute.isLoading && minuteRows.length === 0 && (
        <>
          {fetchMinute.isPending ? (
            <div className="flex items-center justify-center h-full gap-2 text-xs text-accent">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              <span>正在获取分钟K数据…</span>
            </div>
          ) : isIndex ? (
            <div className="flex items-center justify-center h-full text-xs text-muted">指数暂无分钟数据</div>
          ) : sourceIsNone ? (
            <div className="flex flex-col items-center justify-center h-full gap-3">
              <div className="text-xs text-muted">该日暂无分钟数据（数据源未提供）</div>
              <button
                onClick={() => fetchMinute.mutate()}
                className="px-4 py-1.5 rounded-btn bg-elevated text-secondary text-xs font-medium hover:bg-elevated/80 transition-colors duration-150"
              >
                重新获取
              </button>
            </div>
          ) : minuteDismissed ? (
            <div className="flex flex-col items-center justify-center h-full gap-3">
              <div className="text-xs text-muted">暂无分钟数据</div>
              <button
                onClick={() => setMinuteDismissed(false)}
                className="px-4 py-1.5 rounded-btn bg-elevated text-secondary text-xs font-medium hover:bg-elevated/80 transition-colors duration-150"
              >
                获取分钟K
              </button>
            </div>
          ) : (
            <div className="flex flex-col items-center justify-center h-full gap-4">
              <div className="text-sm text-foreground">是否立即获取最近5日分钟K？</div>
              <div className="flex items-center gap-3">
                <button
                  onClick={() => fetchMinute.mutate()}
                  className="px-4 py-1.5 rounded-btn bg-accent/90 text-base text-xs font-medium hover:bg-accent transition-colors duration-150"
                >
                  确定
                </button>
                <button
                  onClick={() => setMinuteDismissed(true)}
                  className="px-4 py-1.5 rounded-btn bg-elevated text-secondary text-xs hover:bg-elevated/80 transition-colors duration-150"
                >
                  取消
                </button>
              </div>
            </div>
          )}
        </>
      )}
      {minuteRows.length > 0 && (
        <EChartsIntraday
          data={minuteRows}
          height={height}
          prevClose={prevClose}
          date={date}
          symbol={symbol}
          name={name}
          priceLimit={minute.data?.price_limit ?? undefined}
          onPriceHover={onPriceHover}
          onPriceDoubleClick={onPriceDoubleClick}
          currentPrice={currentPrice}
          priceLines={priceLines}
          compact={compact}
        />
      )}
    </div>
  )
}
