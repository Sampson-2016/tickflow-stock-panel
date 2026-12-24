import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  Bookmark,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  GripVertical,
  Plus,
  RotateCcw,
  Trash2,
} from 'lucide-react'
import { cn } from '@/lib/cn'
import { api } from '@/lib/api'
import { StockIntradayChart, aggregateTicksToMinuteRows } from '@/components/StockIntradayChart'
import { computeIntradayAverage } from '@/lib/intraday-chart'
import { StockDailyKChart } from '@/components/StockDailyKChart'
import type { IntradayTradeMark } from '@/components/EChartsIntraday'
import { marketOf } from '@/lib/tradingSessions'
import type { TSignalItem } from './api'
import { buildTradeMarksBySymbol, fetchRecentMarks, recentMarksKey } from './signalMarks'

export interface GridLayout {
  cols: number
  rows: number
}

export interface GridStock {
  symbol: string
  name: string
}

/** 已保存的多股同列组合（别名 + 行列 + 置顶选股 + 拖拽顺序） */
export interface GridPreset {
  id: string
  name: string
  cols: number
  rows: number
  pinned: string[]
  order: string[]
  updatedAt?: number
}

type CellMode = 'intraday' | 'daily'

interface Props {
  layout: GridLayout
  /** 全部持仓（已按「勾选置顶 → 拖拽交换 → 列表顺序」排好的显示顺序） */
  items: GridStock[]
  /** 已勾选置顶的 symbol */
  pinned: string[]
  onTogglePin: (symbol: string) => void
  /** 恢复默认顺序（清空勾选与交换） */
  onResetOrder: () => void
  /** 交换两个标的的格子位置（其余格子不动） */
  onSwap: (a: string, b: string) => void
  /** 双击格子进入单股详情 */
  onOpenSingle: (symbol: string) => void
  intradayKind: 'real' | 'mock'
  refetchIntervalMs?: number | false
  /** 当前点击的今日信号（与单股一致：所在格子高亮该信号并画紫色竖虚线；
   *  若标的在网格其他页则自动翻到该页；若不在网格里则提示并可切单股查看） */
  activeSignal?: TSignalItem | null
  /** 已保存的组合配置（如 美股 / AH股），点击即可恢复行列、置顶选股与顺序 */
  presets: GridPreset[]
  activePresetId: string | null
  /** 当前配置与激活组合不一致（用户又改了行列/选股/顺序） */
  activePresetDirty: boolean
  onApplyPreset: (preset: GridPreset) => void
  onSavePreset: (name: string, targetId?: string | null) => void
  onDeletePreset: (id: string) => void
  /** 应用组合时递增 → 翻回第 1 页（首次挂载不触发） */
  resetPageKey?: number
}

/** 单格：标头（名称/现价/涨跌幅 + 分时/日K 切换）+ 迷你图。
 *  单击图表=十字光标定位（与单股分时一致）；双击格子=进入单股详情；
 *  拖拽左上角手柄=与其他格子交换位置。 */
function GridCell({
  stock,
  marks,
  intradayKind,
  refetchIntervalMs,
  onOpenSingle,
  focusSignal,
  mode,
  onModeChange,
  isDragSource,
  isDropTarget,
  onHeaderPointerDown,
  onHeaderPointerMove,
  onHeaderPointerUp,
  onHeaderPointerCancel,
}: {
  stock: GridStock
  marks: IntradayTradeMark[] | undefined
  intradayKind: 'real' | 'mock'
  refetchIntervalMs?: number | false
  onOpenSingle: (symbol: string) => void
  /** 当前点击的信号正好属于本格（非空即定位目标） */
  focusSignal: TSignalItem | null
  /** 当前格图表类型（由外层统一管理：全局一键切换 + 单格可独立覆盖） */
  mode: CellMode
  onModeChange: (mode: CellMode) => void
  /** 正在被拖动（拖拽源格） */
  isDragSource: boolean
  /** 当前悬停的交换目标格 */
  isDropTarget: boolean
  onHeaderPointerDown: (e: React.PointerEvent<HTMLDivElement>) => void
  onHeaderPointerMove: (e: React.PointerEvent<HTMLDivElement>) => void
  onHeaderPointerUp: (e: React.PointerEvent<HTMLDivElement>) => void
  onHeaderPointerCancel: (e: React.PointerEvent<HTMLDivElement>) => void
}) {

  // 与 StockIntradayChart 内部同 queryKey（同 symbol/kind/days）→ react-query 去重，
  // 这里用同一份数据算标头现价/涨跌幅，不产生额外请求
  const market = marketOf(stock.symbol)
  const days = market === 'US' ? 2 : 1
  const tickQ = useQuery({
    queryKey: ['free-realtime', 'intraday', stock.symbol, intradayKind ?? '', days] as const,
    queryFn: () => api.freeRealtimeIntraday(stock.symbol, intradayKind, days),
    refetchInterval: refetchIntervalMs,
    placeholderData: (prev) => prev,
  })
  const rows = (tickQ.data?.rows ?? []) as Array<Record<string, unknown>>
  const lastRow = rows.length ? rows[rows.length - 1] : null
  const price = lastRow ? Number(lastRow.last_price) : NaN
  const prevClose = lastRow ? Number(lastRow.prev_close) : NaN
  const hasQuote = Number.isFinite(price) && price > 0
  const pct = hasQuote && Number.isFinite(prevClose) && prevClose > 0
    ? (price - prevClose) / prevClose * 100
    : null
  const priceDecimals = hasQuote && price < 10 ? 3 : 2

  // 当前日内均价（黄线，与分时图同口径：按分钟聚合后的累计成交额/累计成交量），
  // 只取最新交易日，避免多日窗口把前一日的累计量额混进来
  const avgPrice = useMemo(() => {
    if (!rows.length) return null
    const lastDate = String(rows[rows.length - 1]?.trade_date ?? '')
    const dayRows = lastDate
      ? rows.filter((r) => String(r.trade_date ?? '') === lastDate)
      : rows
    const minuteRows = aggregateTicksToMinuteRows(dayRows, { skipInitialCumulative: market === 'US' })
    const avg = computeIntradayAverage(minuteRows)
    const v = avg.length ? avg[avg.length - 1] : null
    return v != null && Number.isFinite(v) && v > 0 ? v : null
  }, [rows, market])
  // 现价相对当日均价的偏离（正=价在均价上方，红；负=下方，绿）
  const avgDevPct = avgPrice != null && hasQuote
    ? ((price - avgPrice) / avgPrice) * 100
    : null
  const avgDevText = avgDevPct == null
    ? ''
    : `${avgDevPct > 0 ? '+' : ''}${avgDevPct.toFixed(2)}%`

  // 点击信号定位到本格时：若本格正处于「日K」，自动切回分时以展示高亮竖线
  useEffect(() => {
    if (!focusSignal) return
    if (mode === 'daily') onModeChange('intraday')
    // 仅在点击新信号时触发；用户随后手动切日K不抢回
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusSignal])

  // 量测图表区实际高度，驱动 ECharts 自适应（窗口缩放/布局变更自动重算）
  const bodyRef = useRef<HTMLDivElement>(null)
  const [chartH, setChartH] = useState(0)
  useEffect(() => {
    const el = bodyRef.current
    if (!el) return
    const measure = () => {
      const h = Math.floor(el.clientHeight)
      if (h > 0) setChartH((prev) => (prev === h ? prev : h))
    }
    measure()
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  // 分时 tick 路径需要非空 date 才启用（实际展示日期以接口返回的 date 为准）
  const todayStr = useMemo(() => new Date().toLocaleDateString('sv-SE'), [])

  return (
    <div
      data-grid-symbol={stock.symbol}
      onDoubleClick={() => onOpenSingle(stock.symbol)}
      className={cn(
        'relative min-h-0 min-w-0 flex flex-col overflow-hidden rounded-card border border-border bg-surface',
        isDragSource && 'opacity-50 border-accent/70',
        // 拖拽悬停目标：整圈高亮提示松手即交换
        isDropTarget && 'border-accent ring-2 ring-accent/70 shadow-lg',
        // 点击信号的定位反馈：目标格整圈高亮（跨页自动翻页后一眼找到）
        focusSignal && !isDropTarget && 'border-accent/70 ring-2 ring-accent/60',
      )}
    >
      {/* 标头（整条标题栏可拖动交换；分时/日K 按钮单独响应点击） */}
      <div
        className={cn(
          'flex items-center gap-1 h-7 shrink-0 px-1.5 border-b border-border/60 bg-elevated/40 select-none touch-none',
          isDragSource ? 'cursor-grabbing' : 'cursor-grab',
        )}
        title="按住标题栏拖到其他格子交换位置，双击查看单股详情"
        onPointerDown={onHeaderPointerDown}
        onPointerMove={onHeaderPointerMove}
        onPointerUp={onHeaderPointerUp}
        onPointerCancel={onHeaderPointerCancel}
      >
        <span
          className="shrink-0 -ml-0.5 p-0.5 text-muted hover:text-foreground"
          title="按住标题栏拖到其他格子交换位置"
        >
          <GripVertical className="h-3 w-3" />
        </span>
        <span
          className="min-w-0 flex-1 truncate text-[11px] font-medium text-foreground"
          title={`${stock.name || stock.symbol} ${stock.symbol}`}
        >
          {stock.name || stock.symbol}
        </span>
        {hasQuote && (
          <span
            className={cn(
              'shrink-0 font-mono text-[11px] font-medium whitespace-nowrap',
              pct == null ? 'text-foreground' : pct >= 0 ? 'text-bull' : 'text-bear',
            )}
          >
            {price.toFixed(priceDecimals)}
            {pct != null && (
              <span className="ml-1.5 text-[10px]">
                {pct >= 0 ? '+' : ''}
                {pct.toFixed(2)}%
              </span>
            )}
          </span>
        )}
        {avgPrice != null && (
          <span
            className="shrink-0 ml-1.5 font-mono text-[10px] text-muted whitespace-nowrap"
            title={
              `当前日内均价（分时黄线）${avgPrice.toFixed(priceDecimals)}` +
              (avgDevPct == null ? '' : `，现价偏离 ${avgDevText}`)
            }
          >
            <span className="opacity-70">均价</span>{' '}
            <span className="text-secondary">{avgPrice.toFixed(priceDecimals)}</span>
            {avgDevPct != null && (
              <span className={cn('ml-1.5', Math.abs(avgDevPct) < 0.005 ? 'text-muted' : avgDevPct > 0 ? 'text-bull' : 'text-bear')}>
                {avgDevPct > 0 ? '+' : ''}
                {avgDevPct.toFixed(2)}%
              </span>
            )}
          </span>
        )}
        <div
          className="shrink-0 inline-flex rounded overflow-hidden border border-border/70 text-[10px] leading-none"
          onClick={(e) => e.stopPropagation()}
          onDoubleClick={(e) => e.stopPropagation()}
        >
          {(['intraday', 'daily'] as const).map((m) => (
            <button
              key={m}
              type="button"
              onClick={() => onModeChange(m)}
              className={cn(
                'px-1.5 py-1 transition-colors',
                mode === m
                  ? 'bg-accent/20 text-accent font-medium'
                  : 'bg-elevated text-muted hover:text-secondary',
              )}
              title={m === 'intraday' ? '分时图' : '日K线'}
            >
              {m === 'intraday' ? '分时' : '日K'}
            </button>
          ))}
        </div>
      </div>

      {/* 图表区 */}
      <div ref={bodyRef} className="relative flex-1 min-h-0 min-w-0 overflow-hidden">
        {chartH > 30 && (
          mode === 'intraday' ? (
            <StockIntradayChart
              symbol={stock.symbol}
              date={todayStr}
              height={chartH}
              name={stock.name}
              intradayKind={intradayKind}
              refetchIntervalMs={refetchIntervalMs}
              tradeMarks={marks}
              compact
            />
          ) : (
            <StockDailyKChart
              symbol={stock.symbol}
              // 日K 默认附带「成交量」副图（约占 118px），扣掉后恰好填满格子高度
              height={Math.max(48, chartH - 118)}
              showIndicatorControls={false}
              showMarkerToggle={false}
              showInfoBar={false}
              visibleBars={60}
              className="w-full"
            />
          )
        )}
      </div>
    </div>
  )
}

export function MultiStockGrid({
  layout,
  items,
  pinned,
  onTogglePin,
  onResetOrder,
  onSwap,
  onOpenSingle,
  intradayKind,
  refetchIntervalMs,
  activeSignal,
  presets,
  activePresetId,
  activePresetDirty,
  onApplyPreset,
  onSavePreset,
  onDeletePreset,
  resetPageKey,
}: Props) {
  const capacity = Math.max(1, layout.cols * layout.rows)
  // 当前页持久化：刷新后保持上次翻到的页；布局变更时重置回第 1 页
  const GRID_PAGE_KEY = 'positionT.gridPage'
  const [page, setPageState] = useState(() => {
    try {
      const n = parseInt(localStorage.getItem(GRID_PAGE_KEY) ?? '', 10)
      return Number.isFinite(n) && n >= 0 ? n : 0
    } catch {
      return 0
    }
  })
  const setPage = (next: number) => {
    setPageState(next)
    try {
      localStorage.setItem(GRID_PAGE_KEY, String(next))
    } catch {
      // ignore
    }
  }
  const [pickerOpen, setPickerOpen] = useState(false)
  const [presetOpen, setPresetOpen] = useState(false)
  const [presetName, setPresetName] = useState('')
  const activePreset = activePresetId ? presets.find((p) => p.id === activePresetId) ?? null : null
  const trimmedPresetName = presetName.trim()
  const matchedPreset = trimmedPresetName
    ? presets.find((p) => p.name === trimmedPresetName) ?? null
    : null
  const submitPreset = (target?: GridPreset) => {
    if (target) {
      onSavePreset(target.name, target.id)
      setPresetOpen(false)
      return
    }
    if (!trimmedPresetName) return
    onSavePreset(trimmedPresetName)
    setPresetName('')
    setPresetOpen(false)
  }
  // 全部格子统一图表类型（分时/日K）+ 单格覆盖：
  // 外层一键切换会清空所有单格覆盖，让当前及后续页全部一致；单格按钮仍可单独改
  const [bulkMode, setBulkMode] = useState<CellMode>(() => {
    try {
      return localStorage.getItem('positionT.gridCellMode') === 'daily' ? 'daily' : 'intraday'
    } catch {
      return 'intraday'
    }
  })
  const [cellModes, setCellModes] = useState<Record<string, CellMode>>(() => {
    try {
      const raw = JSON.parse(localStorage.getItem('positionT.gridCellModes') || '{}')
      const out: Record<string, CellMode> = {}
      if (raw && typeof raw === 'object') {
        for (const [k, v] of Object.entries(raw)) {
          if (v === 'intraday' || v === 'daily') out[k] = v
        }
      }
      return out
    } catch {
      return {}
    }
  })
  const persistCellModes = (next: Record<string, CellMode>) => {
    try {
      if (Object.keys(next).length === 0) localStorage.removeItem('positionT.gridCellModes')
      else localStorage.setItem('positionT.gridCellModes', JSON.stringify(next))
    } catch {
      // ignore
    }
  }
  const applyBulkMode = (next: CellMode) => {
    setBulkMode(next)
    setCellModes({})
    persistCellModes({})
    try {
      localStorage.setItem('positionT.gridCellMode', next)
    } catch {
      // ignore
    }
  }
  const handleCellModeChange = (symbol: string, next: CellMode) => {
    setCellModes((prev) => {
      const copy = { ...prev }
      if (next === bulkMode) delete copy[symbol]
      else copy[symbol] = next
      persistCellModes(copy)
      return copy
    })
  }
  const totalPages = Math.max(1, Math.ceil(items.length / capacity))
  const safePage = Math.min(page, totalPages - 1)

  // 布局切换（行列变化）时回到第 1 页；首次挂载保留 localStorage 里上次的页码
  const layoutKeyRef = useRef(`${layout.cols}x${layout.rows}`)
  useEffect(() => {
    const key = `${layout.cols}x${layout.rows}`
    if (layoutKeyRef.current === key) return
    layoutKeyRef.current = key
    setPage(0)
  }, [layout.cols, layout.rows])
  // 应用已保存组合：即使行列相同也翻回第 1 页（置顶选股在首页）
  const resetPageKeyRef = useRef(resetPageKey ?? 0)
  useEffect(() => {
    if (resetPageKey === undefined) return
    if (resetPageKeyRef.current === resetPageKey) return
    resetPageKeyRef.current = resetPageKey
    setPage(0)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resetPageKey])
  // 持仓尚未加载完 / 股票数变少时把页码夹回有效范围（避免瞬间把持久化页码冲成 0）
  useEffect(() => {
    if (items.length === 0) return
    if (page > totalPages - 1) setPage(totalPages - 1)
  }, [items.length, page, totalPages])

  // 点击今日信号时：若该标的在网格中（含其他页）自动翻到它所在页，命中高亮
  useEffect(() => {
    if (!activeSignal) return
    const idx = items.findIndex((it) => it.symbol === activeSignal.symbol)
    if (idx < 0) return
    setPage(Math.floor(idx / capacity))
    // 仅在「新点击某条信号 / 布局变化」时定位，避免持仓轮询刷新后把用户手动翻页弹回
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSignal, capacity, items.length])

  // 键盘 ← / → 翻页（输入框内不触发）
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return
      if (e.key === 'ArrowLeft') setPage(Math.max(0, safePage - 1))
      if (e.key === 'ArrowRight') setPage(Math.min(totalPages - 1, safePage + 1))
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [totalPages, safePage])

  // 全部持仓最近信号（不带 today=1；具体落在哪一天由 EChartsIntraday 按图表交易日过滤）
  // 与单股详情共用同一份查询缓存
  const marksQ = useQuery({
    queryKey: recentMarksKey(intradayKind),
    queryFn: () => fetchRecentMarks(intradayKind),
    refetchInterval: refetchIntervalMs || 8000,
  })
  const marksBySymbol = useMemo(
    () => buildTradeMarksBySymbol(marksQ.data?.items, activeSignal),
    [marksQ.data, activeSignal],
  )

  // 当前点击的信号标的是否在多股同列（全部持仓）中；不在则给出提示 + 单股查看入口
  const activeInGrid = !activeSignal || items.some((it) => it.symbol === activeSignal.symbol)

  const pinnedSet = useMemo(() => new Set(pinned), [pinned])
  const start = safePage * capacity
  const pageItems = items.slice(start, start + capacity)

  // ── 拖拽交换（自定义指针拖拽，替换 dnd-kit）──
  // 原因：卡片内嵌 ECharts 画布，dnd-kit 的 transform 位移 + 插入排序动画在网格里表现为
  // 「其他格让位、松手却只互换」且手柄过小不好抓。改为按住标题栏拖动：
  // 拖动时跟随光标显示名称浮标、高亮悬停目标格，松手即与目标格互换（其余格不动）。
  const dragRef = useRef<{
    symbol: string
    name: string
    pointerId: number
    startX: number
    startY: number
    moved: boolean
  } | null>(null)
  const [dragSymbol, setDragSymbol] = useState<string | null>(null)
  const [dragPos, setDragPos] = useState<{ x: number; y: number } | null>(null)
  const [dropTarget, setDropTarget] = useState<string | null>(null)

  const resetCellDrag = () => {
    dragRef.current = null
    setDragSymbol(null)
    setDragPos(null)
    setDropTarget(null)
  }

  const symbolAtPoint = (x: number, y: number): string | null => {
    const el = document.elementFromPoint(x, y)
    const card = el?.closest('[data-grid-symbol]')
    return card?.getAttribute('data-grid-symbol') ?? null
  }

  const handleCellPointerDown = (stock: GridStock, e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    if ((e.target as HTMLElement).closest('button')) return
    e.preventDefault()
    try {
      e.currentTarget.setPointerCapture(e.pointerId)
    } catch {
      // ignore
    }
    dragRef.current = {
      symbol: stock.symbol,
      name: stock.name || stock.symbol,
      pointerId: e.pointerId,
      startX: e.clientX,
      startY: e.clientY,
      moved: false,
    }
  }

  const handleCellPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const info = dragRef.current
    if (!info || info.pointerId !== e.pointerId) return
    if (!info.moved) {
      if (Math.hypot(e.clientX - info.startX, e.clientY - info.startY) < 5) return
      info.moved = true
      setDragSymbol(info.symbol)
    }
    setDragPos({ x: e.clientX, y: e.clientY })
    const target = symbolAtPoint(e.clientX, e.clientY)
    setDropTarget(target && target !== info.symbol ? target : null)
  }

  const handleCellPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    const info = dragRef.current
    if (!info || info.pointerId !== e.pointerId) return
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId)
      }
    } catch {
      // ignore
    }
    if (info.moved) {
      const target = symbolAtPoint(e.clientX, e.clientY)
      if (target && target !== info.symbol) onSwap(info.symbol, target)
    }
    resetCellDrag()
  }

  const handleCellPointerCancel = () => {
    if (dragRef.current) resetCellDrag()
  }

  // 卸载或退出网格视图时清理未结束的拖拽
  useEffect(() => () => {
    dragRef.current = null
  }, [])

  return (
    <div className="flex flex-1 min-h-0 flex-col gap-2">
      {/* 工具条：选股置顶 / 恢复默认 / 翻页 */}
      <div className="flex items-center gap-2 shrink-0 flex-wrap">
        {/* 全部格子统一切换 分时 / 日K（保留格子内独立切换） */}
        <div
          className="inline-flex h-7 rounded-btn overflow-hidden border border-border text-[11px] leading-none"
          title="一键切换多股同列全部格子的图表类型；格内仍可单独切换"
        >
          {(['intraday', 'daily'] as const).map((m) => (
            <button
              key={m}
              type="button"
              onClick={() => applyBulkMode(m)}
              className={cn(
                'px-2.5 transition-colors',
                bulkMode === m
                  ? 'bg-accent text-white font-medium'
                  : 'bg-elevated text-secondary hover:text-foreground hover:bg-elevated/70',
              )}
              title={m === 'intraday' ? '全部切换为分时图' : '全部切换为日K线'}
            >
              {m === 'intraday' ? '分时' : '日K'}
            </button>
          ))}
        </div>
        <div className="relative">
          <button
            type="button"
            onClick={() => { setPresetOpen(false); setPickerOpen((v) => !v) }}
            className="inline-flex items-center gap-1 h-7 px-2 rounded-btn border border-border bg-elevated text-[11px] text-secondary hover:text-foreground hover:bg-elevated/70"
            title="勾选置顶到首页的股票（最多当前格子数）"
          >
            <Check className="h-3.5 w-3.5" /> 选股 {pinned.length}/{capacity}
          </button>
          {pickerOpen && (
            <>
              <div
                className="fixed inset-0 z-20"
                onClick={() => setPickerOpen(false)}
                aria-hidden="true"
              />
              <div className="absolute left-0 top-full mt-1 z-30 w-60 max-h-80 overflow-y-auto rounded-card border border-border bg-surface p-1.5 shadow-xl">
                <div className="px-1.5 py-1 text-[10px] leading-relaxed text-muted">
                  勾选的股票按列表顺序排在首页（最多 {capacity} 只），其余按列表顺序排在后面
                </div>
                {items.map((it) => {
                  const checked = pinnedSet.has(it.symbol)
                  const disabled = !checked && pinned.length >= capacity
                  return (
                    <button
                      key={it.symbol}
                      type="button"
                      disabled={disabled}
                      onClick={() => onTogglePin(it.symbol)}
                      className={cn(
                        'w-full flex items-center gap-2 rounded-btn px-2 py-1.5 text-xs text-left hover:bg-elevated',
                        disabled && 'opacity-40 cursor-not-allowed',
                      )}
                    >
                      <span
                        className={cn(
                          'h-3.5 w-3.5 shrink-0 rounded border grid place-items-center',
                          checked ? 'bg-accent border-accent text-white' : 'border-border bg-elevated',
                        )}
                      >
                        {checked && <Check className="h-3 w-3" />}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-foreground">{it.name || it.symbol}</span>
                      <span className="shrink-0 font-mono text-[10px] text-muted">{it.symbol}</span>
                    </button>
                  )
                })}
              </div>
            </>
          )}
        </div>
        <div className="relative">
          <button
            type="button"
            onClick={() => { setPickerOpen(false); setPresetOpen((v) => !v) }}
            className={cn(
              'inline-flex items-center gap-1 h-7 px-2 rounded-btn border text-[11px] transition-colors',
              presetOpen || activePreset
                ? 'border-accent/50 bg-accent/10 text-accent'
                : 'border-border bg-elevated text-secondary hover:text-foreground hover:bg-elevated/70',
            )}
            title="保存 / 切换多股同列组合（如 美股、AH股）"
          >
            <Bookmark className="h-3.5 w-3.5" />
            {activePreset ? activePreset.name : '组合'}
            {activePreset && activePresetDirty && (
              <span className="text-[9px] opacity-80">·已改</span>
            )}
            <ChevronDown className="h-3 w-3" />
          </button>
          {presetOpen && (
            <>
              <div
                className="fixed inset-0 z-20"
                onClick={() => setPresetOpen(false)}
                aria-hidden="true"
              />
              <div className="absolute left-0 top-full mt-1 z-30 w-72 max-h-[360px] overflow-y-auto rounded-card border border-border bg-surface p-2 shadow-xl">
                <div className="px-1 py-0.5 text-[10px] text-muted">已保存的组合（点击切换）</div>
                {presets.length === 0 ? (
                  <div className="px-1.5 py-2 text-[11px] leading-relaxed text-muted">
                    还没有保存的组合。配好行列与选股后，在下方输入别名保存，下次一键切回。
                  </div>
                ) : (
                  <div className="flex flex-col gap-0.5">
                    {presets.map((p) => {
                      const isActive = p.id === activePresetId
                      const avail = p.pinned.filter((sym) => items.some((it) => it.symbol === sym)).length
                      const total = p.pinned.length
                      return (
                        <div
                          key={p.id}
                          className={cn(
                            'flex items-center gap-1 rounded-btn border px-1.5 py-1 text-xs transition-colors',
                            isActive ? 'border-accent/50 bg-accent/10' : 'border-transparent hover:bg-elevated',
                          )}
                        >
                          <button
                            type="button"
                            onClick={() => { onApplyPreset(p); setPresetOpen(false) }}
                            className="min-w-0 flex-1 flex items-center gap-1.5 text-left"
                            title={`切换到组合「${p.name}」`}
                          >
                            {isActive && <Check className="h-3 w-3 shrink-0 text-accent" />}
                            <span className={cn('truncate', isActive ? 'text-accent font-medium' : 'text-foreground')}>
                              {p.name}
                            </span>
                            <span className="ml-auto shrink-0 font-mono text-[10px] text-muted">
                              {p.rows}×{p.cols}
                              {total > 0 ? ` · ${avail}/${total}只` : ''}
                            </span>
                            {isActive && activePresetDirty && (
                              <span className="shrink-0 text-[9px] text-muted">已改</span>
                            )}
                          </button>
                          <button
                            type="button"
                            onClick={() => onDeletePreset(p.id)}
                            className="shrink-0 p-1 text-muted hover:text-bear transition-colors"
                            title={`删除组合「${p.name}」`}
                            aria-label={`删除组合 ${p.name}`}
                          >
                            <Trash2 className="h-3 w-3" />
                          </button>
                        </div>
                      )
                    })}
                  </div>
                )}
                <div className="mt-2 pt-2 border-t border-border">
                  <div className="px-1 pb-1 text-[10px] text-muted">
                    保存当前配置（{layout.rows}行×{layout.cols}列 · 置顶 {pinned.length} 只）
                  </div>
                  <div className="flex items-center gap-1">
                    <input
                      value={presetName}
                      onChange={(e) => setPresetName(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault()
                          submitPreset()
                        }
                      }}
                      maxLength={24}
                      placeholder="别名，如 美股 / AH股"
                      className="min-w-0 flex-1 h-7 rounded-btn border border-border bg-elevated px-2 text-[11px] text-foreground placeholder:text-muted focus:outline-none focus:border-accent"
                    />
                    <button
                      type="button"
                      disabled={!trimmedPresetName}
                      onClick={() => submitPreset()}
                      className="shrink-0 inline-flex items-center gap-1 h-7 px-2 rounded-btn border border-accent bg-accent text-white text-[11px] disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      <Plus className="h-3 w-3" /> {matchedPreset ? '覆盖' : '保存'}
                    </button>
                  </div>
                  {trimmedPresetName && matchedPreset && (
                    <div className="px-1 pt-1 text-[10px] text-muted">
                      已存在同名组合「{matchedPreset.name}」，保存将覆盖其配置
                    </div>
                  )}
                  {activePreset && activePresetDirty && (
                    <button
                      type="button"
                      onClick={() => submitPreset(activePreset)}
                      className="mt-1.5 w-full h-7 rounded-btn border border-border bg-elevated text-[11px] text-secondary hover:text-foreground"
                    >
                      覆盖保存当前「{activePreset.name}」的修改
                    </button>
                  )}
                </div>
              </div>
            </>
          )}
        </div>
        <button
          type="button"
          onClick={onResetOrder}
          className="inline-flex items-center gap-1 h-7 px-2 rounded-btn border border-border bg-elevated text-[11px] text-secondary hover:text-foreground hover:bg-elevated/70"
          title="清除勾选置顶与拖拽交换，恢复持仓列表默认顺序"
        >
          <RotateCcw className="h-3.5 w-3.5" /> 恢复默认顺序
        </button>
        <span className="hidden md:inline text-[10px] text-muted">
          拖格子标题栏交换位置 · 双击格子看单股详情
        </span>
        <div className="ml-auto flex items-center gap-1">
          <button
            type="button"
            disabled={safePage <= 0}
            onClick={() => setPage(Math.max(0, safePage - 1))}
            className="h-7 w-7 grid place-items-center rounded-btn border border-border bg-elevated text-secondary hover:text-foreground disabled:opacity-40 disabled:cursor-not-allowed"
            title="上一页（←）"
            aria-label="上一页"
          >
            <ChevronLeft className="h-3.5 w-3.5" />
          </button>
          <span className="px-1 text-[11px] font-mono text-secondary whitespace-nowrap">
            {safePage + 1}/{totalPages}
          </span>
          <button
            type="button"
            disabled={safePage >= totalPages - 1}
            onClick={() => setPage(Math.min(totalPages - 1, safePage + 1))}
            className="h-7 w-7 grid place-items-center rounded-btn border border-border bg-elevated text-secondary hover:text-foreground disabled:opacity-40 disabled:cursor-not-allowed"
            title="下一页（→）"
            aria-label="下一页"
          >
            <ChevronRight className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {activeSignal && !activeInGrid && (
        <div className="flex items-center gap-2 shrink-0 rounded-btn border border-accent/40 bg-accent/10 px-2.5 py-1.5 text-[11px] text-secondary">
          <span className="min-w-0 truncate">
            信号标的{' '}
            <span className="font-medium text-foreground">
              {activeSignal.name || activeSignal.symbol}
            </span>{' '}
            不在当前多股同列中
          </span>
          <button
            type="button"
            onClick={() => onOpenSingle(activeSignal.symbol)}
            className="ml-auto shrink-0 h-6 px-2 rounded-btn border border-accent/50 bg-accent text-white text-[11px] hover:opacity-90"
          >
            单股查看
          </button>
        </div>
      )}

      {items.length === 0 ? (
        <div className="flex-1 min-h-0 grid place-items-center rounded-card border border-border bg-surface text-sm text-muted">
          监控列表为空 — 请先在左侧「添加」要做 T 的标的
        </div>
      ) : (
        <div
          className="flex-1 min-h-0 grid gap-1.5"
          style={{
            gridTemplateColumns: `repeat(${layout.cols}, minmax(0, 1fr))`,
            gridTemplateRows: `repeat(${layout.rows}, minmax(0, 1fr))`,
          }}
        >
              {Array.from({ length: capacity }).map((_, i) => {
                const stock = pageItems[i]
                if (!stock) {
                  return (
                    <div
                      key={`empty-${i}`}
                      className="min-h-0 min-w-0 rounded-card border border-dashed border-border/70 bg-surface/40 grid place-items-center text-[10px] text-muted/70"
                    >
                      空位
                    </div>
                  )
                }
                return (
                  <GridCell
                    key={stock.symbol}
                    stock={stock}
                    marks={marksBySymbol.get(stock.symbol)}
                    intradayKind={intradayKind}
                    refetchIntervalMs={refetchIntervalMs}
                    onOpenSingle={onOpenSingle}
                    focusSignal={activeSignal && activeSignal.symbol === stock.symbol ? activeSignal : null}
                    mode={cellModes[stock.symbol] ?? bulkMode}
                    onModeChange={(m) => handleCellModeChange(stock.symbol, m)}
                    isDragSource={dragSymbol === stock.symbol}
                    isDropTarget={dropTarget === stock.symbol}
                    onHeaderPointerDown={(e) => handleCellPointerDown(stock, e)}
                    onHeaderPointerMove={handleCellPointerMove}
                    onHeaderPointerUp={handleCellPointerUp}
                    onHeaderPointerCancel={handleCellPointerCancel}
                  />
                )
              })}
        </div>
      )}

      {/* 拖拽跟随浮标：显示正在拖动的标的；pointer-events-none 不遮挡命中检测 */}
      {dragSymbol && dragPos && (
        <div
          className="fixed z-[90] pointer-events-none rounded-btn border border-accent bg-surface/95 px-2 py-1 text-[11px] font-medium text-foreground shadow-xl"
          style={{ left: dragPos.x + 12, top: dragPos.y + 12 }}
        >
          {items.find((it) => it.symbol === dragSymbol)?.name || dragSymbol}
        </div>
      )}
    </div>
  )
}
