import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import { ChevronDown, ChevronUp, RefreshCw } from 'lucide-react'
import { cn } from '@/lib/cn'
import { useChartTheme } from '@/lib/theme'
import { tSignalApi } from './api'

const KOSPI_OPEN_KEY = 'positionT.kospiOpen'
const AVG_COLOR = '#F59E0B'
const UP_COLOR = '#F04438'
const DOWN_COLOR = '#12B76A'
const FLAT_COLOR = '#98A2B3'

function pctColor(pct: number): string {
  return pct > 0.005 ? UP_COLOR : pct < -0.005 ? DOWN_COLOR : FLAT_COLOR
}

/**
 * 韩国综合指数 (KOSPI) 分时参考条。
 *
 * 韩国交易所 09:00-15:30 KST = 北京 08:00-14:30（无午休），
 * 比 A 股早开 1.5 小时且下午 14:30 收盘，盘中可作为 A 股走势的领先/对照参照。
 * 放在分时决策页右侧主区顶部，可折叠；折叠状态持久化。
 */
export function KospiStrip({ className }: { className?: string }) {
  const [open, setOpen] = useState(() => {
    try {
      return localStorage.getItem(KOSPI_OPEN_KEY) !== '0'
    } catch {
      return true
    }
  })
  const toggleOpen = () => {
    setOpen((v) => {
      const next = !v
      try {
        localStorage.setItem(KOSPI_OPEN_KEY, next ? '1' : '0')
      } catch {
        // ignore
      }
      return next
    })
  }

  const q = useQuery({
    queryKey: ['t-signal', 'kospi-intraday'] as const,
    queryFn: tSignalApi.kospiIntraday,
    refetchInterval: (query) => (query.state.data?.trading ? 15000 : 60000),
    placeholderData: (prev) => prev,
  })
  const data = q.data
  const ct = useChartTheme()

  const boxRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)

  const rows = data?.rows ?? []
  const hasData = rows.length > 0
  const marks = data?.marks ?? []

  // 展开且有数据时才挂载图表（无数据时渲染占位文案）；尺寸变化自动 resize
  useEffect(() => {
    if (!open || !hasData || !boxRef.current) return
    const chart = echarts.init(boxRef.current)
    chartRef.current = chart
    const ro = new ResizeObserver(() => chart.resize())
    ro.observe(boxRef.current)
    return () => {
      ro.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [open, hasData])
  const rowsKey = rows.length ? `${rows.length}-${rows[0].ts_ms}-${rows[rows.length - 1].ts_ms}-${rows[rows.length - 1].price}-${marks.length}-${marks[marks.length - 1]?.ts_ms ?? 0}` : ''
  useEffect(() => {
    const chart = chartRef.current
    if (!chart || !data || rows.length === 0) return
    const times = rows.map((r) => r.time)
    const prices = rows.map((r) => r.price)
    const avgs = rows.map((r) => r.avg_price)
    const prevClose = data.prev_close
    const lineColor = pctColor(data.change_pct)
    const areaColor =
      data.change_pct >= 0 ? 'rgba(240,68,56,0.14)' : 'rgba(18,183,106,0.14)'
    const vals = [...prices, ...avgs, prevClose].filter((v) => Number.isFinite(v) && v > 0)
    const min0 = Math.min(...vals)
    const max0 = Math.max(...vals)
    const pad = Math.max((max0 - min0) * 0.08, prevClose * 0.0005)
    const markByTs = new Map(marks.map((m) => [m.ts_ms, m]))
    const markTimeSet = new Set(marks.map((m) => m.time))
    const option: EChartsOption = {
      animation: false,
      grid: { left: 8, right: 58, top: 14, bottom: 20 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: ct.tooltipBg,
        borderColor: ct.tooltipBorder,
        textStyle: { color: ct.tooltipText, fontSize: 11 },
        axisPointer: { type: 'line', lineStyle: { color: ct.crosshair, type: 'dashed' } },
        formatter: (params: any) => {
          const arr = Array.isArray(params) ? params : [params]
          const idx = arr[0]?.dataIndex ?? 0
          const row = rows[idx]
          if (!row) return ''
          const pct = prevClose > 0 ? ((row.price - prevClose) / prevClose) * 100 : 0
          const color = pctColor(pct)
          const mark = markByTs.get(row.ts_ms)
          const markHtml = mark
            ? `<div style="margin-top:2px;color:${mark.kind === 'bottom' ? UP_COLOR : DOWN_COLOR}">` +
              `${mark.side === 'sell' ? 'S' : 'B'} ${mark.signal} · 此后${mark.kind === 'bottom' ? '拉升' : '回落'} ${mark.move_pct.toFixed(2)}%` +
              `</div>`
            : ''
          return (
            `<div style="font-size:11px;line-height:1.5">` +
            `<div style="opacity:.7">${data.date} ${row.time} 北京</div>` +
            `<div>KOSPI <b style="color:${color}">${row.price.toFixed(2)}</b> ` +
            `<span style="color:${color}">${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%</span></div>` +
            `<div style="opacity:.75">均价 ${row.avg_price.toFixed(2)}</div>` +
            markHtml +
            `</div>`
          )
        },
      },
      xAxis: {
        type: 'category',
        data: times,
        boundaryGap: false,
        axisLine: { lineStyle: { color: ct.border } },
        axisTick: { show: false },
        axisLabel: {
          color: ct.text,
          fontSize: 9,
          interval: (idx: number, value: string) =>
            idx === 0 || value.endsWith(':00') || idx === times.length - 1,
        },
      },
      yAxis: {
        type: 'value',
        position: 'right',
        min: min0 - pad,
        max: max0 + pad,
        splitNumber: 2,
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { lineStyle: { color: ct.grid } },
        axisLabel: {
          color: ct.text,
          fontSize: 9,
          formatter: (v: number) => v.toFixed(2),
        },
      },
      series: ([
        {
          name: 'KOSPI',
          type: 'line',
          data: prices,
          showSymbol: false,
          smooth: false,
          lineStyle: { width: 1.4, color: lineColor },
          itemStyle: { color: lineColor },
          areaStyle: {
            color: {
              type: 'linear',
              x: 0,
              y: 0,
              x2: 0,
              y2: 1,
              colorStops: [
                { offset: 0, color: areaColor },
                { offset: 1, color: 'rgba(0,0,0,0)' },
              ],
            },
          },
          markLine: {
            symbol: 'none',
            silent: true,
            animation: false,
            lineStyle: { color: ct.text, type: 'dashed', width: 0.8, opacity: 0.5 },
            label: { show: false },
            data: [{ yAxis: prevClose }],
          },
        },
        {
          name: '均价',
          type: 'line',
          data: avgs,
          showSymbol: false,
          smooth: false,
          lineStyle: { width: 1, color: AVG_COLOR },
          itemStyle: { color: AVG_COLOR },
        },
        ...(marks.length
          ? [{
              name: '外盘顶底',
              type: 'scatter' as const,
              xAxisIndex: 0,
              yAxisIndex: 0,
              symbol: 'circle',
              symbolSize: 5,
              z: 15,
              silent: true,
              cursor: 'default',
              data: marks
                .filter((m) => markTimeSet.has(m.time))
                .map((m) => {
                  const color = m.kind === 'bottom' ? UP_COLOR : DOWN_COLOR
                  return {
                    value: [m.time, m.price],
                    itemStyle: { color, opacity: 0.95 },
                    label: {
                      show: true,
                      formatter: m.side === 'sell' ? 'S' : 'B',
                      position: m.side === 'sell' ? 'top' : 'bottom',
                      color,
                      fontSize: 8,
                      fontWeight: 700,
                      fontFamily: 'JetBrains Mono, monospace',
                      distance: 1,
                    },
                  }
                }),
            }]
          : []),
      ] as any),
    }
    chart.setOption(option, true)
    // rowsKey 兜底：数据末点变化时即使对象引用复用也刷新
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, ct, rowsKey, open])

  const pct = data?.change_pct ?? 0
  const color = pctColor(pct)

  return (
    <div className={cn('bg-surface border border-border rounded-card overflow-hidden shrink-0', className)}>
      <div className="flex items-center gap-2 px-3 py-1.5 text-[11px] min-w-0">
        <button
          type="button"
          onClick={toggleOpen}
          className="shrink-0 inline-flex items-center gap-1 text-xs font-medium text-foreground hover:text-accent transition-colors"
          title={open ? '收起韩国KOSPI走势' : '展开韩国KOSPI走势'}
          aria-expanded={open}
        >
          {open ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
          韩国KOSPI
        </button>
        {data ? (
          <>
            <span className="shrink-0 text-[10px] text-muted font-mono">{data.date.slice(5)}</span>
            <span className="shrink-0 font-mono font-semibold text-foreground">
              {data.latest.toFixed(2)}
            </span>
            <span className="shrink-0 font-mono font-medium" style={{ color }}>
              {pct >= 0 ? '+' : ''}
              {pct.toFixed(2)}%
            </span>
            <span className="hidden xl:inline shrink-0 text-[10px] text-muted font-mono">
              高 {data.high.toFixed(2)} · 低 {data.low.toFixed(2)} · 均 {data.avg_price.toFixed(2)}
            </span>
            <span
              className={cn(
                'shrink-0 inline-flex items-center rounded-full border px-1.5 py-px text-[10px]',
                data.trading
                  ? 'border-accent/40 bg-accent/10 text-accent'
                  : 'border-border bg-elevated text-muted',
              )}
            >
              {data.trading ? '交易中' : '已收盘'}
            </span>
            {marks.length > 0 && (() => {
              const latest = marks[marks.length - 1]
              const lc = latest.kind === 'bottom' ? UP_COLOR : DOWN_COLOR
              return (
                <>
                  <span className="shrink-0 inline-flex items-center rounded-full border border-border bg-elevated px-1.5 py-px text-[10px] text-secondary">
                    顶底 {marks.length}
                  </span>
                  <span
                    className="hidden sm:inline shrink-0 font-mono text-[10px] font-medium cursor-help"
                    style={{ color: lc }}
                    title={`${latest.reason}（${latest.signal}）`}
                  >
                    最近 {latest.time} {latest.signal}
                  </span>
                </>
              )
            })()}
            <span className="hidden md:inline ml-auto shrink-0 text-[10px] text-muted whitespace-nowrap">
              B 外盘拉升 · S 外盘下跌 · 北京 08:00-14:30
            </span>
          </>
        ) : q.isError ? (
          <>
            <span className="text-muted">KOSPI 拉取失败</span>
            <button
              type="button"
              onClick={() => void q.refetch()}
              className="inline-flex items-center gap-1 rounded-btn border border-border bg-elevated px-1.5 py-0.5 text-[10px] text-secondary hover:text-foreground"
            >
              <RefreshCw className="h-3 w-3" /> 重试
            </button>
          </>
        ) : (
          <span className="text-muted">加载 KOSPI 分时…</span>
        )}
      </div>
      {open && (
        <div className="px-1 pb-1">
          {data && rows.length > 0 ? (
            <div ref={boxRef} className="h-[112px] w-full" />
          ) : (
            <div className="h-[112px] w-full grid place-items-center text-[11px] text-muted">
              {q.isError ? '暂无数据（可点击重试）' : '加载中…'}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
