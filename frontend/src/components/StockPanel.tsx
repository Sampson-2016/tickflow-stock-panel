import { useEffect, useState, useCallback, useRef, useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { X } from 'lucide-react'
import { cn } from '@/lib/cn'
import { api, type KlineRow, type FinancialMetricRecord } from '@/lib/api'
import { useFreeRealtimeIntradayRefetchMs } from '@/custom/free_realtime/hooks'
import { StockInfoBar } from '@/components/StockInfoBar'
import { StockDailyKChart, getDefaultRange, type StockDailyKChartResult } from '@/components/StockDailyKChart'
import { StockIntradayChart } from '@/components/StockIntradayChart'
import type { IntradayTradeMark } from '@/components/EChartsIntraday'
import { useFinancialMetrics } from '@/lib/useFinancials'
import { useCapabilities } from '@/lib/useSharedQueries'
import type { ChartMarker, ChartPriceLine, ChartRange } from '@/components/EChartsCandlestick'
import {
  loadInfoFields,
  saveInfoFields,
  buildInfoExtColumnsParam,
  type ColumnConfig,
} from '@/lib/stock-info-fields'

interface Props {
  symbol: string
  height?: number
  showIntraday?: boolean
  className?: string
  /** 当用户点击蜡烛选中日期时回调（用于外部自动开启分时图）。 */
  onSelectDate?: (date: string) => void
  /** 外部传入的日期范围 */
  dateRange?: { start: string; end: string }
  markers?: ChartMarker[]
  ranges?: ChartRange[]
  priceLines?: ChartPriceLine[]
  showLimitMarkers?: boolean
  showMarkerToggle?: boolean
  /** 加监控回调 (传入后信息条显示 RadioTower 图标) */
  onMonitor?: () => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 自选操作（传入后信息条显示 Star 图标） */
  inWatchlist?: boolean
  onAddToWatchlist?: (groupId: string | null) => void
  onRemoveFromWatchlist?: () => void
  watchlistPending?: boolean
  /** 分时图自动刷新间隔(ms)。false/undefined = 不轮询。个股对话框盘中实时刷新时传入。 */
  refetchIntervalMs?: number | false
  /** 只渲染信息条, 隐藏图表 (用于分时 tab 共享信息条) */
  infoBarOnly?: boolean
  /**
   * 实时分时数据来源：
   * - "mock"：免费行情测试页 mock 循环（走 /free-realtime/intraday?kind=mock）
   * - "real"：真实循环 / 真实盘中（走 /free-realtime/intraday?kind=real）
   * - undefined：默认走 klineMinute（落库分钟K）原有逻辑
   */
  intradayKind?: 'mock' | 'real'
  /** T 信号 B/S 标记 (透传给分时图主图散点)。 */
  tradeMarks?: IntradayTradeMark[]
  /**
   * 仅显示分时图（隐藏日K，分时占满整宽）。日K组件仍挂载（display:none）
   * 以获得日K数据上报（信息条/昨收/默认日期依赖它），只是不占布局。
   */
  intradayOnly?: boolean
  /** 自适应父容器高度：信息条之下图表区填满剩余空间（随窗口/容器尺寸变化实时重算），
   *  避免固定 height 在宽屏/高屏下图表下方大片留白。 */
  autoHeight?: boolean
}

export { getDefaultRange }

export function StockPanel({
  symbol,
  height = 520,
  showIntraday = true,
  className,
  onSelectDate,
  dateRange: externalDateRange,
  markers,
  ranges,
  priceLines,
  tradeMarks,
  showLimitMarkers = true,
  showMarkerToggle = true,
  onMonitor,
  onPriceDoubleClick,
  inWatchlist,
  onAddToWatchlist,
  onRemoveFromWatchlist,
  watchlistPending,
  refetchIntervalMs,
  infoBarOnly = false,
  intradayKind,
  intradayOnly = false,
  autoHeight = false,
}: Props) {
  const [linkedPrice, setLinkedPrice] = useState<number | null>(null)
  // autoHeight: 量测图表区（flex-1）实际高度传递给子图表（分时/日K 均按该高度渲染）
  const chartRowRef = useRef<HTMLDivElement>(null)
  const [autoChartHeight, setAutoChartHeight] = useState<number | undefined>(undefined)
  useEffect(() => {
    if (!autoHeight) {
      setAutoChartHeight(undefined)
      return
    }
    const el = chartRowRef.current
    if (!el) return
    const measure = () => {
      const h = Math.floor(el.clientHeight)
      if (h > 0) setAutoChartHeight((prev) => (prev === h ? prev : h))
    }
    measure()
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [autoHeight])
  const [selectedDate, setSelectedDate] = useState<string | null>(null)
  const [intradayDismissed, setIntradayDismissed] = useState(false)
  // 手机端默认展示分时，可切换到日K；桌面端仍并排展示
  const [mobileChartMode, setMobileChartMode] = useState<'intraday' | 'daily'>('intraday')
  const [dailyResult, setDailyResult] = useState<StockDailyKChartResult | null>(null)
  // 信息条指标配置提升到此层：同时供 StockInfoBar 渲染与 StockDailyKChart 请求 ext 数据
  const [fields, setFields] = useState<ColumnConfig[]>(loadInfoFields)
  const extColumns = useMemo(() => buildInfoExtColumnsParam(fields), [fields])

  const handleFieldsChange = useCallback((next: ColumnConfig[]) => {
    setFields(next)
    saveInfoFields(next)
  }, [])

  // 财务指标：仅当信息条配置含可见的财务字段且用户具备财务数据能力 (financial) 时才请求
  // 无能力时跳过请求, 避免后端抛 CapabilityDenied (403) 导致 free/starter 档弹错误提示
  const { data: caps } = useCapabilities()
  const hasFinancialCap = !!caps?.capabilities?.['financial']
  const hasFinanceField = useMemo(
    () => fields.some(f => f.visible && f.source.type === 'builtin'
      && ['eps', 'bps', 'roe', 'pe_ttm', 'pb', 'gross_margin', 'net_margin', 'debt_ratio', 'revenue_yoy', 'net_income_yoy'].includes(f.source.key)),
    [fields],
  )
  const financials = useFinancialMetrics(hasFinanceField && hasFinancialCap ? symbol : undefined)

  const dateRange = externalDateRange ?? getDefaultRange()

  const handleDateClick = useCallback((date: string) => {
    setSelectedDate(date)
    setIntradayDismissed(false)
    onSelectDate?.(date)
  }, [onSelectDate])

  const rows = dailyResult?.rows ?? []
  const stockInfo = dailyResult?.stockInfo
  const rawRows: KlineRow[] = dailyResult?.rawRows ?? []

  // symbol 变化时重置分时相关状态，避免切股后残留旧日期。
  // 注意：必须跳过首次挂载——重开弹窗时 kline 命中 react-query 缓存，
  // 子组件 onDataChange effect（先于父 effect 执行）会把 dailyResult 置为有效数据，
  // 若此处再无条件清空，会把刚加载的数据抹掉，导致信息条整行消失。
  const prevSymbol = useRef<string | null>(symbol)
  useEffect(() => {
    if (prevSymbol.current === symbol) return
    prevSymbol.current = symbol
    setSelectedDate(null)
    setLinkedPrice(null)
    setDailyResult(null)
    setMobileChartMode('intraday')
  }, [symbol])

  // 当分时开启、无选中日期时，自动选中最新日期
  useEffect(() => {
    if (showIntraday && !selectedDate && rows.length > 0) {
      setSelectedDate(rows[rows.length - 1].date)
    }
  }, [showIntraday, selectedDate, rows])

  const selectedIdx = selectedDate ? rows.findIndex(r => r.date === selectedDate) : -1
  const prevClose = selectedIdx > 0
    ? rows[selectedIdx - 1].close
    : rows.length >= 2
      ? rows[rows.length - 2].close
      : undefined
  if (!symbol) return null

  // 财务指标最新一期（metrics 按 period_end 排序，取首项）
  const financialMetrics: FinancialMetricRecord | undefined = financials.data?.data?.[0]

  // ── 信息条实时覆盖 ──
  // 与 StockDailyKChart 的今日实时蜡烛共享同一 queryKey（react-query 去重，不发额外请求），
  // 取最新 tick 的快照字段传给信息条；无实时数据时 realtime 各字段缺省，信息条回退本地日K。
  const refetchMs = useFreeRealtimeIntradayRefetchMs()
  const liveTickQ = useQuery({
    queryKey: ['free-realtime', 'intraday', symbol, 'real'],
    queryFn: () => api.freeRealtimeIntraday(symbol, 'real'),
    enabled: !!symbol,
    refetchInterval: refetchMs,
  })
  const realtime = useMemo(() => {
    const ticks = (liveTickQ.data?.rows ?? []) as Array<Record<string, unknown>>
    if (ticks.length === 0) return undefined
    const num = (k: string): number | undefined => {
      const v = Number(ticks[ticks.length - 1][k])
      return Number.isFinite(v) && v > 0 ? v : undefined
    }
    return {
      price: num('last_price'),
      prevClose: num('prev_close'),
      open: num('open'),
      high: num('high'),
      low: num('low'),
      volumeHands: num('volume'),
    }
  }, [liveTickQ.data])

  const chartHeight = autoHeight ? (autoChartHeight ?? height) : height
  return (
    <div className={cn(className, autoHeight && 'flex flex-1 flex-col')}>
      <StockInfoBar
        symbol={symbol}
        name={dailyResult?.name}
        stockInfo={stockInfo}
        rows={rawRows}
        realtime={realtime}
        fields={fields}
        onFieldsChange={handleFieldsChange}
        financialMetrics={financialMetrics}
        onMonitor={onMonitor}
        inWatchlist={inWatchlist}
        onAddToWatchlist={onAddToWatchlist}
        onRemoveFromWatchlist={onRemoveFromWatchlist}
        watchlistPending={watchlistPending}
      />

      {infoBarOnly ? null : (
      <>
      {showIntraday && selectedDate && !intradayDismissed && !intradayOnly && (
        <div className="lg:hidden mb-2 inline-flex items-center gap-1 rounded-btn border border-border bg-surface p-1">
          {(['intraday', 'daily'] as const).map((mode) => (
            <button
              key={mode}
              type="button"
              onClick={() => setMobileChartMode(mode)}
              className={cn(
                'h-7 px-3 rounded-btn text-xs font-medium transition-colors',
                mobileChartMode === mode
                  ? 'bg-accent text-white'
                  : 'text-secondary hover:bg-elevated hover:text-foreground',
              )}
            >
              {mode === 'intraday' ? '分时' : '日K'}
            </button>
          ))}
        </div>
      )}
      <div
        ref={chartRowRef}
        className={cn(
          'flex flex-col gap-3 lg:flex-row',
          autoHeight ? 'min-h-0 flex-1 lg:items-stretch' : 'lg:items-start',
        )}
      >
        <StockDailyKChart
          symbol={symbol}
          height={chartHeight}
          className={cn(
            'flex-1 min-w-0',
            intradayOnly
              ? 'hidden'
              : showIntraday && selectedDate && !intradayDismissed
                && mobileChartMode !== 'daily' ? 'hidden lg:block' : '',
          )}
          dateRange={dateRange}
          markers={markers}
          ranges={ranges}
          priceLines={priceLines}
          showLimitMarkers={showLimitMarkers}
          showMarkerToggle={showMarkerToggle}
          linkedPrice={linkedPrice}
          onDateClick={handleDateClick}
          onPriceDoubleClick={onPriceDoubleClick}
          onDataChange={setDailyResult}
          visibleBars={showIntraday ? 40 : 60}
          extColumns={extColumns}
        />

        {showIntraday && selectedDate && !intradayDismissed && (
          <div
            className={cn(
              'relative flex-1 min-w-0',
              intradayOnly
                ? ''
                : 'border-t border-border pt-3 lg:border-t-0 lg:border-l lg:pt-0 lg:pl-3',
              intradayOnly
                ? ''
                : mobileChartMode !== 'intraday' ? 'hidden lg:block' : '',
            )}
          >
            {!intradayOnly && (
            <button
              onClick={() => setIntradayDismissed(true)}
              className="hidden lg:flex absolute -left-1.5 -top-1.5 z-10 h-5 w-5 items-center justify-center rounded-full border border-border bg-surface text-muted shadow-sm transition-colors hover:text-foreground hover:bg-elevated"
              title="收起分时图"
              aria-label="收起分时图"
            >
              <X className="h-3 w-3" />
            </button>
            )}
            <StockIntradayChart
              symbol={symbol}
              date={selectedDate}
              height={chartHeight}
              name={dailyResult?.name}
              prevClose={prevClose}
              onPriceHover={setLinkedPrice}
              onPriceDoubleClick={onPriceDoubleClick}
              currentPrice={rows[rows.length - 1]?.close}
              priceLines={priceLines}
              tradeMarks={tradeMarks}
              refetchIntervalMs={refetchIntervalMs}
              intradayKind={intradayKind}
            />
          </div>
        )}
      </div>
      </>
      )}
    </div>
  )
}
