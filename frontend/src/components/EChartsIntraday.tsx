import { useEffect, useMemo, useRef, useState } from 'react'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import type { MinuteKlineRow, PriceLimitInfo } from '@/lib/api'
import {
  buildPriceMarkLines,
  computeIntradayAverage,
  crosshairLabelStyle,
  dashedCrosshairStyle,
  formatMinuteTime,
  formatVolumeCN,
  inferPriceDecimals,
  FULL_DAY_TIMES,
  FULL_DAY_TIMES_WITH_CALL,
  intradayAreaStyle,
  intradayGrids,
  volItemStyle,
} from '@/lib/intraday-chart'
import { useChartTheme, type ChartTheme } from '@/lib/theme'
import {
  beijingMinutesOfDay,
  categoryAxis,
  cnTradeDateOfTs,
  compressMinute,
  decompressMinute,
  etMinutesOfTs,
  etTimeLabelOfTs,
  marketOf,
  mmddOfDate,
  tickSpec,
  usBucketOfTs,
  usRelMinuteOfTs,
  usSessionLabelOfTs,
  usSessionOfTs,
  usTradeDateOfTs,
  US_SESSION_TABS,
  type Market,
  type MarketSpec,
  type UsSessionKey,
} from '@/lib/tradingSessions'

type YMode = 'adaptive' | 'limit'

// 均价线颜色 (双主题通用); 画布轴/网格/十字线等主题相关色走 ChartTheme
const THEME = {
  avgLine: '#F59E0B',
}

/** 最新价角标: 右上角展示 当前股价 + 相对昨收涨跌幅 (涨红跌绿)。 */
function latestPriceGraphic(latestClose: number | undefined, prevClose: number | undefined, priceDecimals = 2): any {
  if (latestClose == null || !Number.isFinite(latestClose)) return undefined
  if (!prevClose || prevClose <= 0 || !Number.isFinite(prevClose)) return undefined
  const pct = (latestClose - prevClose) / prevClose * 100
  const color = pct > 0.005 ? '#F04438' : pct < -0.005 ? '#12B76A' : '#98A2B3'
  const pctText = `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`
  return {
    type: 'text',
    right: 62,
    top: 6,
    silent: true,
    style: {
      text: `${latestClose.toFixed(priceDecimals)}  ${pctText}`,
      fill: color,
      fontSize: 12,
      fontWeight: 600,
      fontFamily: 'JetBrains Mono, monospace',
    },
  }
}

export interface IntradayTradeMark {
  ts_ms: number
  side: 'buy' | 'sell'
  price: number
  /** 高置信(高分/多策略共振): 正常大小；低置信为观察级，画小点淡显不隐藏。 */
  high?: boolean
  /** 当前点击查看详情的信号：用独立颜色/大点/竖线突出显示。 */
  highlighted?: boolean
}

interface Props {
  data: MinuteKlineRow[]
  height?: number
  prevClose?: number
  date?: string
  priceLimit?: PriceLimitInfo
  onPriceHover?: (price: number | null) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  currentPrice?: number
  priceLines?: { value: number; label?: string; color?: string }[]
  showLimitLines?: boolean
  showAvgLine?: boolean
  /** T 信号 B/S 标记: 主图散点, B(红)=买入倾向在点下方, S(绿)=卖出倾向在点上方。 */
  tradeMarks?: IntradayTradeMark[]
  /** tick 视图模式：true 时只画 data 中已发生的分钟点，不铺满全日时间轴。
   *  用于 RealtimeStore tick 路径（mock/实时盘中增量生成），避免 areaStyle 把 9:30 一直拉到 14:57。
   *  默认 false（历史落库完整分时K，用全日时间轴）。 */
  tickMode?: boolean
  /** 标的代码（决定市场交易时段轴：A股/港股午休与收盘时间不同）。
   *  缺省按 A股处理（指数页等无 symbol 场景）。 */
  symbol?: string
  /** 标的中文名（用于 ST 识别等，可缺省） */
  name?: string
  /** 紧凑模式（多股同列格子用）：隐藏顶部时段页签 / 竞价与 Y 轴按钮 / 两行信息条，
   *  画布占满传入的 height，只保留图表本体（标头由格子自己渲染）。 */
  compact?: boolean
}

const MARK_BUY = '#F04438'
const MARK_SELL = '#12B76A'
const MARK_ACTIVE = '#8B5CF6'

/** epoch ms → 北京时间 'HH:MM' (浏览器本地时区, 与用户环境一致)。 */
function tsToTimeLabel(ts: number): string {
  const d = new Date(ts)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/** B/S 标记散点 series: silent 不干扰十字光标与双击画线交互。
 *  普通信号一组；当前点击的信号单独成组置顶，用紫色大点 + 虚线竖线突出。 */
function tradeMarkSeries(marks: IntradayTradeMark[] | undefined, mapTs: (ts: number) => any): any[] {
  if (!marks || marks.length === 0) return []
  const valid = marks.filter((m) => Number.isFinite(m.ts_ms) && isValidPrice(m.price))
  const build = (list: IntradayTradeMark[], active: boolean) => ({
    name: active ? 'T信号当前' : 'T信号',
    type: 'scatter',
    xAxisIndex: 0,
    yAxisIndex: 0,
    symbol: 'circle',
    symbolSize: active ? 16 : 9,
    z: active ? 20 : 12,
    silent: true,
    cursor: 'default',
    data: list.map((m) => {
      const color = active ? MARK_ACTIVE : (m.side === 'sell' ? MARK_SELL : MARK_BUY)
      const high = active || m.high !== false
      return {
        value: [mapTs(m.ts_ms), m.price],
        symbolSize: active ? 16 : (m.high === false ? 6 : 9),
        itemStyle: active
          ? {
              color,
              borderColor: '#FFFFFF',
              borderWidth: 2,
              shadowBlur: 10,
              shadowColor: 'rgba(139,92,246,0.75)',
            }
          : { color, opacity: high ? 1 : 0.55 },
        label: {
          show: true,
          formatter: m.side === 'sell' ? 'S' : 'B',
          position: m.side === 'sell' ? 'top' : 'bottom',
          color,
          opacity: high ? 1 : 0.7,
          fontSize: active ? 11 : (m.high === false ? 8 : 9),
          fontWeight: 700,
          fontFamily: 'JetBrains Mono, monospace',
          distance: active ? 4 : (m.high === false ? 1 : 2),
        },
      }
    }),
    ...(active && list.length > 0 ? {
      markLine: {
        symbol: 'none',
        silent: true,
        animation: false,
        lineStyle: { color: MARK_ACTIVE, type: 'dashed', width: 1.2 },
        label: { show: false },
        data: [{ xAxis: mapTs(list[0].ts_ms) }],
      },
    } : {}),
  })
  const series: any[] = []
  const regular = valid.filter((m) => !m.highlighted)
  const highlighted = valid.filter((m) => m.highlighted)
  if (regular.length > 0) series.push(build(regular, false))
  if (highlighted.length > 0) series.push(build(highlighted, true))
  return series
}

function fmtAmt(v: number): string {
  if (v >= 1_000_000_000) return `${(v / 1_000_000_000).toFixed(2)}亿`
  if (v >= 10_000) return `${(v / 10_000).toFixed(0)}万`
  return v.toFixed(0)
}

/** 分时悬浮提示 HTML: 时间/价格/涨跌幅/均价/量额, 价格按昨收着色。 */
function intradayTooltipHtml(
  row: MinuteKlineRow,
  avg: number | null | undefined,
  prevClose: number | undefined,
  ct: ChartTheme,
  showAvg: boolean,
  priceDecimals = 2,
  useEastern = false,
): string {
  const hasPrev = prevClose != null && Number.isFinite(prevClose) && prevClose > 0
  const pct = hasPrev ? ((row.close - prevClose) / prevClose) * 100 : null
  const flat = pct != null && Math.abs(pct) < 0.005
  const color = flat ? '#A1A1AA' : (pct ?? 0) < 0 ? '#12B76A' : '#F04438'
  const pctText = pct == null ? '--' : `${pct > 0 ? '+' : ''}${pct.toFixed(2)}%`
  const line = (label: string, value: string, valueColor?: string) =>
    `<div style="display:flex;justify-content:space-between;gap:18px;line-height:1.65">` +
    `<span style="color:${ct.text};opacity:.65">${label}</span>` +
    `<span style="color:${valueColor ?? ct.tooltipText};font-weight:600">${value}</span></div>`
  const bjTime = formatMinuteTime(row.datetime)
  const time = useEastern && typeof row.ts_ms === 'number'
    ? `${bjTime} 北京 / ${etTimeLabelOfTs(row.ts_ms)} ET · ${usSessionLabelOfTs(row.ts_ms)}`
    : bjTime
  // 现价相对日内均线（黄线）的百分比差距：正=价在均线上方（红），负=下方（绿）
  const avgOk = showAvg && avg != null && Number.isFinite(avg) && avg > 0
  const avgDevPct = avgOk ? ((row.close - (avg as number)) / (avg as number)) * 100 : null
  const avgFlat = avgDevPct != null && Math.abs(avgDevPct) < 0.005
  const avgDevColor = avgFlat ? '#A1A1AA' : (avgDevPct ?? 0) < 0 ? '#12B76A' : '#F04438'
  const avgDevText = avgDevPct == null
    ? ''
    : `${avgDevPct > 0 ? '+' : ''}${avgDevPct.toFixed(2)}%`
  return (
    `<div style="min-width:150px;font-family:'JetBrains Mono',monospace;font-size:11px">` +
    `<div style="margin-bottom:4px;font-weight:600">${time}</div>` +
    line('价格', row.close.toFixed(priceDecimals), color) +
    line('涨跌幅', pctText, color) +
    (avgOk ? line('均价', (avg as number).toFixed(priceDecimals), THEME.avgLine) : '') +
    (avgDevPct != null ? line('均线偏离', avgDevText, avgDevColor) : '') +
    line('成交量', formatVolumeCN(row.volume)) +
    line('成交额', fmtAmt(row.amount)) +
    `</div>`
  )
}

function isValidPrice(v: number | null | undefined): v is number {
  return typeof v === 'number' && Number.isFinite(v) && v > 0
}

/** 计算实际涨跌停价 (四舍五入到2位小数) 和实际涨跌停幅度 */
function getLimitPrices(prevClose: number, priceLimit?: PriceLimitInfo): {
  limitUp: number      // 涨停价 (四舍五入)
  limitDown: number    // 跌停价 (四舍五入)
  upPct: number        // 实际涨停幅度 (如 9.97)
  downPct: number      // 实际跌停幅度 (如 -9.97)
} {
  const pct = priceLimit && Number.isFinite(priceLimit.rate) ? priceLimit.rate : 0.10
  const rawUp = prevClose * (1 + pct)
  const rawDown = prevClose * (1 - pct)
  // A股涨跌停价四舍五入到分 (2位小数)
  const limitUp = isValidPrice(priceLimit?.limit_up)
    ? priceLimit.limit_up
    : Math.round(rawUp * 100) / 100
  const limitDown = isValidPrice(priceLimit?.limit_down)
    ? priceLimit.limit_down
    : Math.round(rawDown * 100) / 100
  const upPct = (limitUp - prevClose) / prevClose * 100
  const downPct = (limitDown - prevClose) / prevClose * 100
  return { limitUp, limitDown, upPct, downPct }
}

/** 按 A股板块规则推断涨跌停幅度（与后端 app/price_limits.py 同口径）：
 *  创业板/科创板 20%、北交所 30%、主板 10%；主板 ST 在 2026-07-06 前为 5%。 */
function inferCnPriceLimit(symbol?: string, name?: string, date?: string): PriceLimitInfo | undefined {
  const sym = String(symbol ?? '').trim().toUpperCase()
  if (!/\.(SH|SZ|BJ)$/.test(sym)) return undefined
  const code = sym.split('.')[0]
  let rate = 0.10
  if (sym.endsWith('.BJ')) rate = 0.30
  else if (/^(300|301|688|689)/.test(code)) rate = 0.20
  else if (date && date < '2026-07-06' && /ST/i.test(name ?? '')) rate = 0.05
  return { rate, limit_up: null, limit_down: null, source: 'rule' }
}

/**
 * tick 模式：用压缩交易分钟 value 轴 + [x, value] 二元组数据。
 *
 * 为什么不能用 category 轴：category 轴把 data 数组的元素数等分到轴宽度，
 * 单个点会被画成贯穿整条 x 轴的横线（即使 closes 数组其余位置是 null 也一样）。
 *
 * 为什么不能用 type:'time' 轴：time 轴按钟面时间线性铺开，A股 11:30-13:00 /
 * 港股 12:00-13:00 午休段会占横向空白（东财等主流软件都把这段折叠掉）。
 * 这里把每个点映射到「已交易分钟」位置（compressMinute），午休自动折叠，
 * 且同一套轴天然支持 A股/港股不同交易时段（见 tradingSessions.ts）。
 */
function tickRowX(row: MinuteKlineRow, spec: MarketSpec): number {
  if (spec.useEastern && typeof row.ts_ms === 'number' && Number.isFinite(row.ts_ms)) {
    return tickTsX(row.ts_ms, spec)
  }
  const minute = spec.useEastern && typeof row.ts_ms === 'number'
    ? etMinutesOfTs(row.ts_ms)
    : beijingMinutesOfDay(row.datetime)
  return compressMinute(minute, spec)
}

function tickTsX(ts: number, spec: MarketSpec): number {
  if (spec.useEastern) {
    // 多日连续轴（全览）：每个交易日占 1440 个压缩分钟，按交易日索引拼接
    if (spec.usDays && spec.usDays.length > 0) {
      const idx = spec.usDays.indexOf(usTradeDateOfTs(ts))
      if (idx < 0) return -1e9
      return idx * 1440 + usRelMinuteOfTs(ts)
    }
    return compressMinute(etMinutesOfTs(ts), spec)
  }
  const d = new Date(ts)
  return compressMinute(d.getHours() * 60 + d.getMinutes() + d.getSeconds() / 60, spec)
}

const NICE_PCT_STEPS = [0.02, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1, 1.5, 2, 2.5, 3, 4, 5, 10, 20]

/**
 * 自适应 Y 轴范围（A股/港股/美股统一，仿富途口径）：
 * 以昨收为 0%，取所有价格点（开高低收/均价）实际涨跌幅与 0% 基准线的 min/max，
 * 上下留 8% 余量后把边界吸附到「漂亮」的百分比刻度步长（0.05%/0.1%/0.2%/0.25%/0.5%/1%…），
 * 使曲线尽量占满图高、左右轴刻度数字干净；昨收 0% 线始终包含在区间内。
 */
function computeAdaptivePctAxis(prevClose: number, values: Array<number | null | undefined>) {
  if (!Number.isFinite(prevClose) || prevClose <= 0) return null
  let lo = 0
  let hi = 0
  let any = false
  for (const v of values) {
    if (v == null || !Number.isFinite(v)) continue
    any = true
    const p = (v - prevClose) / prevClose * 100
    if (p < lo) lo = p
    if (p > hi) hi = p
  }
  if (!any) return null
  // 极小波动时保底 0.2% 跨度，避免几个价位的跳动被放大成巨幅波动
  if (hi - lo < 0.2) {
    const mid = (lo + hi) / 2
    lo = mid - 0.1
    hi = mid + 0.1
  }
  const pad = Math.max((hi - lo) * 0.08, 0.02)
  lo -= pad
  hi += pad
  const rough = (hi - lo) / 4
  const step = NICE_PCT_STEPS.find((s) => s >= rough) ?? 25
  lo = Math.floor(lo / step + 1e-9) * step
  hi = Math.ceil(hi / step - 1e-9) * step
  return {
    lo,
    hi,
    step,
    priceMin: prevClose * (1 + lo / 100),
    priceMax: prevClose * (1 + hi / 100),
  }
}

function buildTickOption(
  data: MinuteKlineRow[],
  prevClose: number | undefined,
  avgPrices: number[],
  lineColor: string,
  areaColor: string,
  yMode: YMode,
  ct: ChartTheme,
  spec: MarketSpec,
  priceLimit?: PriceLimitInfo,
  showLimitLines = true,
  showAvgLine = true,
  priceLines: Props['priceLines'] = [],
  tradeMarks: IntradayTradeMark[] = [],
  priceDecimals = 2,
): EChartsOption {
  // 每个点映射到压缩交易分钟位置（午休/非交易段折叠到段边界；美股按美东时段）
  const xs = data.map((row) => tickRowX(row, spec))
  const closePairs: [number, number][] = []
  const avgPairs: [number, number][] = []
  const volPairs: [number, number][] = []
  for (let i = 0; i < data.length; i++) {
    const x = xs[i]
    closePairs.push([x, data[i].close])
    avgPairs.push([x, avgPrices[i]])
    volPairs.push([x, data[i].volume])
  }

  // Y 轴范围：A股/港股/美股统一走自适应（见 computeAdaptivePctAxis），
  // 紧贴实际波动区间、曲线占满图高；左价格轴与右百分比轴共用同一刻度段, 网格线严格对齐;
  // 无昨收回退到原自适应范围
  const pctAxis = data.length > 0
    ? computeAdaptivePctAxis(prevClose ?? NaN, [
        ...data.flatMap((row) => [row.open, row.high, row.low, row.close]),
        ...avgPrices,
      ])
    : null

  let yMinAdj: number
  let yMaxAdj: number
  // 涨跌停 markLine（仅在 limit 模式下显示，与 buildOption 行为一致）
  const markLineData = buildPriceMarkLines(prevClose, priceLines, ct.crosshair, ct.text, ct.tooltipBg)
  // 右轴百分比刻度规格：自适应模式用吸附步长；涨跌停模式按涨跌停对称
  let axisSpec = pctAxis
  if (showLimitLines && yMode === 'limit' && isValidPrice(prevClose) && data.length > 0) {
    const monitoredDiff = priceLines.reduce((largest, line) => (
      Number.isFinite(line.value) && line.value > 0
        ? Math.max(largest, Math.abs(line.value - prevClose))
        : largest
    ), 0) * 1.05
    const { limitUp, limitDown } = getLimitPrices(prevClose, priceLimit)
    const limitDiff = Math.max(limitUp - prevClose, prevClose - limitDown, monitoredDiff)
    yMinAdj = prevClose - limitDiff
    yMaxAdj = prevClose + limitDiff
    const limPct = limitDiff / prevClose * 100
    axisSpec = {
      lo: -limPct,
      hi: limPct,
      step: limPct / 2,
      priceMin: yMinAdj,
      priceMax: yMaxAdj,
    }
    markLineData.push(
      {
        yAxis: limitUp,
        lineStyle: { color: 'rgba(199,64,64,0.4)', type: 'dashed', width: 1 },
        label: { show: false },
        symbol: 'none',
      },
      {
        yAxis: limitDown,
        lineStyle: { color: 'rgba(45,155,101,0.4)', type: 'dashed', width: 1 },
        label: { show: false },
        symbol: 'none',
      },
    )
  } else if (pctAxis) {
    yMinAdj = pctAxis.priceMin
    yMaxAdj = pctAxis.priceMax
  } else {
    const allValues: number[] = []
    if (prevClose != null) allValues.push(prevClose)
    for (const row of data) allValues.push(row.close)
    for (const a of avgPrices) if (a != null) allValues.push(a)
    const yMin = Math.min(...allValues)
    const yMax = Math.max(...allValues)
    const yPad = (yMax - yMin) * 0.1 || 1
    yMinAdj = yMin - yPad
    yMaxAdj = yMax + yPad
  }

  // 美股全览：用极淡底色区分盘前/盘中/盘后/夜盘（多日轴每天重复一段）；单时段视图不需要分段
  const sessionMarkArea = (() => {
    if (!spec.useEastern) return undefined
    if ((spec.usSession ?? 'all') !== 'all') return undefined
    const days = spec.usDays && spec.usDays.length > 0 ? spec.usDays.length : 1
    const blocks: Array<[number, number, string, string]> = [
      [0, 330, '盘前', 'rgba(148,163,184,0.06)'],
      [330, 720, '盘中', 'rgba(59,130,246,0.05)'],
      [720, 960, '盘后', 'rgba(148,163,184,0.06)'],
      [960, 1440, '夜盘', 'rgba(139,92,246,0.06)'],
    ]
    const data: any[] = []
    for (let i = 0; i < days; i++) {
      const base = i * 1440
      for (const [start, end, name, color] of blocks) {
        data.push([
          { xAxis: base + start, name, itemStyle: { color } },
          { xAxis: base + end },
        ])
      }
    }
    return {
      silent: true,
      label: {
        show: true,
        position: 'insideTop' as const,
        color: ct.text,
        fontSize: 9,
        opacity: 0.65,
      },
      data,
    }
  })()

  const series: any[] = [
    {
      name: '价格',
      type: 'line',
      data: closePairs,
      smooth: false,
      symbol: 'none',
      cursor: 'crosshair',
      lineStyle: { width: 1.2, color: lineColor },
      areaStyle: intradayAreaStyle(areaColor),
      // tick 模式下不要 connectNulls，让 echarts 在 gap 处断开
      connectNulls: false,
      markLine: markLineData.length > 0 ? { symbol: 'none', data: markLineData, animation: false, silent: true } : undefined,
      markArea: sessionMarkArea,
    },
  ]
  if (showAvgLine) {
    series.push({
      name: '均价',
      type: 'line',
      data: avgPairs,
      smooth: false,
      symbol: 'none',
      cursor: 'crosshair',
      lineStyle: { width: 1, color: THEME.avgLine },
      connectNulls: false,
    })
  }
  series.push({
    name: '成交量',
    type: 'bar',
    xAxisIndex: 1,
    yAxisIndex: 1,
    // 分钟模式同样给柱宽上限，防止数据稀疏时巨柱
    barMaxWidth: 6,
    barMinWidth: 1,
    // 悬浮提示成交量按 万/亿 手格式化，避免默认 tooltip 显示原始长数字
    tooltip: { valueFormatter: (v: number) => formatVolumeCN(v) },
    data: volPairs.map(([t, v], i) => ({
      value: [t, v],
      itemStyle: { color: volItemStyle(data[i].close, data[i].open) },
    })),
  })
  // T 信号 B/S 标记: ts_ms → 压缩交易分钟定位
  series.push(...tradeMarkSeries(tradeMarks, (ts) => tickTsX(ts, spec)))
  // 当前展示区间是否真有成交量（美股盘前/夜盘免费源累计量不变 → 分钟增量全 0）
  const hasVolume = data.some((row) => Number(row.volume) > 0)

  return {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: ct.tooltipBg,
      borderColor: ct.tooltipBorder,
      borderWidth: 1,
      padding: [6, 8],
      textStyle: { color: ct.tooltipText, fontSize: 11 },
      axisPointer: {
        type: 'cross',
        label: {
          backgroundColor: ct.tooltipBg,
          borderColor: ct.tooltipBorder,
          borderWidth: 1,
          padding: [2, 5],
          color: ct.tooltipText,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
        },
      },
      formatter: (params: any) => {
        const list = Array.isArray(params) ? params : [params]
        const p = list.find((x: any) => x?.seriesName === '价格') ?? list[0]
        const raw = Array.isArray(p?.value) ? p.value[0] : p?.axisValue
        const val = typeof raw === 'number' ? raw : Number(raw)
        if (!Number.isFinite(val) || xs.length === 0) return ''
        let idx = 0
        let best = Infinity
        for (let i = 0; i < xs.length; i++) {
          const diff = Math.abs(xs[i] - val)
          if (diff < best) {
            best = diff
            idx = i
          }
        }
        return intradayTooltipHtml(data[idx], avgPrices[idx], prevClose, ct, showAvgLine, priceDecimals, !!spec.useEastern)
      },
    },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    grid: intradayGrids(),
    xAxis: [
      {
        // 压缩交易分钟轴: 午休/非交易段折叠, 刻度固定在交易时段关键位置
        type: 'value',
        min: 0,
        max: spec.total,
        // 关键时间刻度: A股 9:15竞价/9:30/10:30/11:30|13:00/14:00/15:00;
        // 港股 9:30/10:30/12:00|13:00/14:00/15:00/16:00 (见 tradingSessions.ts)
        // @ts-expect-error customValues 为 ECharts 5.5 运行时特性, 类型定义尚未收录
        customValues: Object.keys(spec.ticks).map(Number).sort((a, b) => a - b),
        axisPointer: {
          show: true,
          lineStyle: dashedCrosshairStyle(ct.crosshair),
          label: {
            ...crosshairLabelStyle(ct.tooltipBg, ct.tooltipBorder, ct.tooltipText),
            formatter: (params: any) => {
              const v = params?.value
              if (typeof v !== 'number' || !Number.isFinite(v)) return ''
              return decompressMinute(v, spec)
            },
          },
        },
        axisLine: { show: false },
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          lineHeight: spec.useEastern ? 12 : undefined,
          interval: spec.useEastern ? 0 : undefined,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: any) => {
            const n = typeof v === 'number' ? v : Number(v?.value)
            return Number.isFinite(n) ? (spec.ticks[n] ?? '') : ''
          },
        },
        axisTick: { show: false },
        splitLine: { show: true, lineStyle: { color: ct.grid } },
      },
      {
        type: 'value',
        gridIndex: 1,
        min: 0,
        max: spec.total,
        axisPointer: {
          show: true,
          label: {
            ...crosshairLabelStyle(ct.tooltipBg, ct.tooltipBorder, ct.tooltipText),
            formatter: (params: any) => {
              const v = params?.value
              if (typeof v !== 'number' || !Number.isFinite(v)) return ''
              return decompressMinute(v, spec)
            },
          },
        },
        axisLine: { show: false },
        axisLabel: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
      },
    ],
    yAxis: [
      {
        type: 'value',
        min: yMinAdj,
        max: yMaxAdj,
        // 有昨收时按刻度步长切分（A股 4 段 / 美股按吸附后的百分比步长）, 左右轴网格线严格对齐
        interval: axisSpec
          ? (yMaxAdj - yMinAdj) / Math.max(1, Math.round((axisSpec.hi - axisSpec.lo) / axisSpec.step))
          : undefined,
        splitArea: { show: false },
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { lineStyle: { color: ct.grid } },
        axisPointer: {
          label: {
            formatter: (params: any) => {
              const v = params?.value
              return typeof v === 'number' && Number.isFinite(v) ? v.toFixed(priceDecimals) : ''
            },
          },
        },
        // min/max/interval 均为浮点计算值(如 pctAxis.priceMin = prevClose*(1+lo/100))时,
        // ECharts 会按原始浮点打印刻度(如 499.48934), 必须显式格式化为两位小数
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => v.toFixed(priceDecimals),
        },
      },
      {
        type: 'value',
        gridIndex: 1,
        splitNumber: 2,
        max: hasVolume ? undefined : 1,
        splitArea: { show: false },
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { lineStyle: { color: ct.grid } },
        // 成交量轴刻度按 万/亿 手格式化，避免出现 300000002 这种原始长数字
        axisPointer: {
          label: { formatter: (params: any) => formatVolumeCN(params?.value) },
        },
        axisLabel: {
          show: hasVolume,
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => formatVolumeCN(v),
        },
      },
      // 右侧百分比轴: 与左侧价格轴同范围, 刻度即涨跌幅。
      // 注意必须追加在数组末尾(yAxisIndex 2): 成交量 series 固定引用 yAxisIndex 1,
      // 插在中间会把成交量轴挤到 2 导致 xAxis/yAxis grid 不一致, setOption 抛错
      ...(axisSpec ? [{
        type: 'value' as const,
        position: 'right' as const,
        gridIndex: 0,
        min: axisSpec.lo,
        max: axisSpec.hi,
        interval: axisSpec.step,
        splitArea: { show: false },
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
        axisPointer: {
          label: {
            formatter: (params: any) => {
              const v = params?.value
              if (typeof v !== 'number' || !Number.isFinite(v)) return ''
              if (Math.abs(v) < axisSpec.step * 0.25) return '0.00%'
              return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
            },
          },
        },
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => {
            if (Math.abs(v) < axisSpec.step * 0.25) return '0.00%'
            return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
          },
        },
      }] : []),
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], start: 0, end: 100 },
      { type: 'inside', yAxisIndex: [0], start: 0, end: 100, zoomOnMouseWheel: false, moveOnMouseWheel: false },
    ],
    graphic: latestPriceGraphic(data[data.length - 1]?.close, prevClose, priceDecimals),
    series,
  }
}

function buildOption(data: MinuteKlineRow[], prevClose: number | undefined, avgPrices: number[], lineColor: string, areaColor: string, yMode: YMode, ct: ChartTheme, priceLimit?: PriceLimitInfo, showLimitLines = true, showAvgLine = true, priceLines: Props['priceLines'] = [], times: string[] = FULL_DAY_TIMES, tickMode: boolean = false, currentPrice?: number, tradeMarks?: IntradayTradeMark[], market: Market = 'CN', priceDecimals = 2, spec?: MarketSpec): EChartsOption {
  if (tickMode) {
    // 从 times 推断 showCallAuction：times[0] === "09:15" 表示含集合竞价段
    const showCallAuction = times.length > 0 && times[0] === '09:15'
    const useSpec = spec ?? tickSpec(market, showCallAuction, data[0]?.ts_ms, 'all')
    return buildTickOption(data, prevClose, avgPrices, lineColor, areaColor, yMode, ct, useSpec, priceLimit, showLimitLines, showAvgLine, priceLines, tradeMarks, priceDecimals)
  }
  // 将数据映射到全天时间轴上的正确位置
  const timeIndexMap = new Map(times.map((t, i) => [t, i]))
  const closes = new Array(times.length).fill(null) as (number | null)[]
  const highs = new Array(times.length).fill(null) as (number | null)[]
  const lows = new Array(times.length).fill(null) as (number | null)[]
  const avgData = new Array(times.length).fill(null) as (number | null)[]
  const volumes = new Array(times.length).fill(null) as (any | null)[]

  for (let i = 0; i < data.length; i++) {
    const timeKey = formatMinuteTime(data[i].datetime)
    const idx = timeIndexMap.get(timeKey)
    if (idx !== undefined) {
      closes[idx] = data[i].close
      highs[idx] = data[i].high
      lows[idx] = data[i].low
      avgData[idx] = avgPrices[i]
      volumes[idx] = {
        value: data[i].volume,
        itemStyle: { color: volItemStyle(data[i].close, data[i].open) },
      }
    }
  }

  const markLineData = buildPriceMarkLines(prevClose, priceLines, ct.crosshair, ct.text, ct.tooltipBg)

  let yMin: number | undefined
  let yMax: number | undefined
  let yInterval: number | undefined
  if (isValidPrice(prevClose) && data.length > 0) {
    const priceValues: Array<number | null | undefined> = [
      ...closes,
      ...highs,
      ...lows,
      ...(showAvgLine ? avgData : []),
    ]

    if (showLimitLines && yMode === 'limit') {
      const monitoredDiff = priceLines.reduce((largest, line) => (
        Number.isFinite(line.value) && line.value > 0
          ? Math.max(largest, Math.abs(line.value - prevClose))
          : largest
      ), 0) * 1.05
      const { limitUp, limitDown } = getLimitPrices(prevClose, priceLimit)
      const limitDiffUp = limitUp - prevClose
      const limitDiffDown = prevClose - limitDown
      const limitDiff = Math.max(limitDiffUp, limitDiffDown)
      // 涨跌停模式: Y 轴按实际涨跌停价
      const maxDiff = Math.max(limitDiff, monitoredDiff)
      yMin = prevClose - maxDiff
      yMax = prevClose + maxDiff
      yInterval = maxDiff
      // 加 markLine 标注涨停价和跌停价 (仅虚线, 不显示文字)
      markLineData.push(
        {
          yAxis: limitUp,
          lineStyle: { color: 'rgba(199,64,64,0.4)', type: 'dashed', width: 1 },
          label: { show: false },
          symbol: 'none',
        },
        {
          yAxis: limitDown,
          lineStyle: { color: 'rgba(45,155,101,0.4)', type: 'dashed', width: 1 },
          label: { show: false },
          symbol: 'none',
        },
      )
    } else {
      // 自适应模式（A股/港股/美股统一）：紧贴实际波动区间，曲线占满图高
      const adaptive = computeAdaptivePctAxis(prevClose, priceValues)
      if (adaptive) {
        yMin = adaptive.priceMin
        yMax = adaptive.priceMax
        yInterval = prevClose * adaptive.step / 100
      }
    }
  }

  // x 轴标签：按市场交易时段生成槽位刻度（类目轴槽位为连续交易分钟，
  // 午休段不占位——11:30 与 13:00 相邻槽位合并标注；港股 12:00/13:00 同理）
  const xAxisLabelMap = categoryAxis(market, times[0] === '09:15').tickLabels
  const xAxisLabelFormatter = (_value: string, idx: number) => {
    return xAxisLabelMap[idx] ?? ''
  }

  return {
    animation: false,
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: 'transparent',
      borderWidth: 0,
      textStyle: { fontSize: 0 },
      formatter: () => '',
      axisPointer: {
        type: 'cross',
        label: {
          show: true,
          backgroundColor: ct.tooltipBg,
          borderColor: ct.tooltipBorder,
          borderWidth: 1,
          padding: [2, 5],
          color: ct.tooltipText,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
        },
        crossStyle: dashedCrosshairStyle(ct.crosshair),
        lineStyle: dashedCrosshairStyle(ct.crosshair),
      },
    },
    axisPointer: {
      link: [{ xAxisIndex: 'all' }],
    },
    grid: intradayGrids(),
    xAxis: [
      {
        type: 'category',
        data: times,
        boundaryGap: false,
        axisPointer: {
          show: true,
          lineStyle: dashedCrosshairStyle(ct.crosshair),
          label: {
            ...crosshairLabelStyle(ct.tooltipBg, ct.tooltipBorder, ct.tooltipText),
            formatter: (params: any) => params.value ?? '',
          },
        },
        axisLine: { show: false },
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: xAxisLabelFormatter,
          interval: 0,
        },
        axisTick: { show: false },
        splitLine: {
          show: true,
          lineStyle: { color: ct.grid },
        },
      },
      {
        type: 'category',
        gridIndex: 1,
        data: times,
        boundaryGap: false,
        axisLine: { show: false },
        axisLabel: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
      },
    ],
    yAxis: [
      {
        type: 'value',
        min: yMin,
        max: yMax,
        interval: yInterval,
        splitArea: { show: false },
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { lineStyle: { color: ct.grid } },
        axisPointer: {
          label: {
            formatter: (params: any) => {
              const v = params.value
              return typeof v === 'number' ? v.toFixed(priceDecimals) : ''
            },
          },
        },
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => v.toFixed(priceDecimals),
        },
      },
      {
        scale: true,
        gridIndex: 1,
        splitNumber: 2,
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
        axisLabel: { show: false },
      },
      ...(isValidPrice(prevClose) && yMin != null && yMax != null ? [{
        type: 'value' as const,
        position: 'right' as const,
        gridIndex: 0,
        min: yMin,
        max: yMax,
        interval: yInterval,
        splitArea: { show: false },
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
        axisPointer: {
          label: {
            formatter: (params: any) => {
              const v = params.value
              if (typeof v !== 'number') return ''
              const pct = (v - prevClose) / prevClose * 100
              if (Math.abs(pct) < 0.01) return '0.00%'
              return (pct > 0 ? '+' : '') + pct.toFixed(2) + '%'
            },
          },
        },
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => {
            const pct = (v - prevClose) / prevClose * 100
            if (Math.abs(pct) < 0.01) return '0.00%'
            return (pct > 0 ? '+' : '') + pct.toFixed(2) + '%'
          },
        },
      }] : []),
    ],
    series: [
      {
        name: '价格',
        type: 'line',
        data: closes,
        smooth: false,
        symbol: 'none',
        cursor: 'crosshair',
        lineStyle: { width: 1.2, color: lineColor },
        // tick 模式：禁用 areaStyle，避免单点被 echarts 拉满到 x 轴末端
        // （category 轴 + areaStyle 会把 1 个点的面积填充到整条 x 轴宽度）
        areaStyle: tickMode ? undefined : intradayAreaStyle(areaColor),
        // 关闭 connectNulls：tick 视图下只画已发生分钟点，
        // 不用直线把 null 间隙连接起来（否则只有 1 个点时会从 9:30 拉直线到 14:57）
        connectNulls: false,
        markLine: markLineData.length > 0 ? { symbol: 'none', data: markLineData, animation: false, silent: true } : undefined,
      },
      ...(showAvgLine ? [{
        name: '均价',
        type: 'line' as const,
        data: avgData,
        smooth: false,
        symbol: 'none',
        cursor: 'crosshair',
        lineStyle: { width: 1, color: THEME.avgLine },
        connectNulls: false,
      }] : []),
      {
        name: '成交量',
        type: 'bar',
        data: volumes,
        xAxisIndex: 1,
        yAxisIndex: 1,
        cursor: 'crosshair',
        // time 轴上 ECharts 按相邻点最小间隔自动推算柱宽：
        // tick 稀疏时（如 1x mock 首分钟只有 1-2 个点）会算出占轴 2/3 的巨柱，
        // 必须给上限；同时保底下限避免密集时不可见
        barMaxWidth: 6,
        barMinWidth: 1,
      },
      // T 信号 B/S 标记: ts_ms → 'HH:MM' 映射到类目轴, 不在全日时间轴上的点丢弃
      ...tradeMarkSeries(
        (tradeMarks ?? []).filter((m) => timeIndexMap.has(tsToTimeLabel(m.ts_ms))),
        tsToTimeLabel,
      ),
    ],
    graphic: latestPriceGraphic(currentPrice ?? data[data.length - 1]?.close, prevClose, priceDecimals),
  }
}

export function EChartsIntraday({
  data,
  height = 320,
  prevClose,
  date,
  priceLimit,
  onPriceHover,
  onPriceDoubleClick,
  currentPrice,
  priceLines,
  showLimitLines = true,
  showAvgLine = true,
  tickMode = false,
  tradeMarks,
  symbol,
  name,
  compact = false,
}: Props) {
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)
  const roRef = useRef<ResizeObserver | null>(null)
  const moRef = useRef<MutationObserver | null>(null)
  const priceDoubleClickHandlerRef = useRef<((event: { offsetX: number; offsetY: number }) => void) | null>(null)
  const dataRef = useRef(data)
  // tick 模式 ref：updateAxisPointer 回调读取（避免重建 chart）
  const tickModeRef = useRef(tickMode)
  tickModeRef.current = tickMode
  const currentPriceRef = useRef(currentPrice)
  currentPriceRef.current = currentPrice
  const onPriceHoverRef = useRef(onPriceHover)
  onPriceHoverRef.current = onPriceHover
  const onPriceDoubleClickRef = useRef(onPriceDoubleClick)
  onPriceDoubleClickRef.current = onPriceDoubleClick
  // 全日索引 → 数据数组索引 的映射 (ref 避免重建 chart)
  const fullDayToDataIdx = useRef<Map<number, number>>(new Map())
  // tick 模式 hover 用: 每行的压缩交易分钟位置 (ref 避免重建 chart)
  const rowXsRef = useRef<number[]>([])

  const [infoIdx, setInfoIdx] = useState(data.length - 1)
  const [yMode, setYMode] = useState<YMode>('adaptive')
  // 是否显示集合竞价段（9:15-9:29），默认开启，与测试页 mock 起点 09:15 对齐
  const [showCallAuction, setShowCallAuction] = useState(true)
  // null = 自动：默认跟随当前美东时间所处时段（盘前/盘中/盘后/夜盘）；点击页签后固定为用户选择。
  // 手动选择按「标的+北京自然日」持久化，刷新后仍停在原时段（隔日自动失效回到自动）
  const usSessionChoiceKey = symbol
    ? `tf.usSession.${symbol.toUpperCase()}.${cnTradeDateOfTs(Date.now())}`
    : ''
  const [usSessionChoice, setUsSessionChoice] = useState<UsSessionKey | null>(() => {
    if (!usSessionChoiceKey) return null
    try {
      const v = localStorage.getItem(usSessionChoiceKey)
      return US_SESSION_TABS.some((t) => t.key === v) ? (v as UsSessionKey) : null
    } catch {
      return null
    }
  })
  const ct = useChartTheme()
  // 市场交易时段轴: 港股 9:30-12:00/13:00-16:00, 美股按美东分时段, 其余按 A股 (含可选竞价段)
  const market = marketOf(symbol)
  // 涨跌停幅度：优先用后端给的 priceLimit；tick 路径没有时按板块规则推断（10%/20%/30%）
  const effectivePriceLimit = useMemo(
    () => priceLimit ?? (market === 'CN' ? inferCnPriceLimit(symbol, name, date) : undefined),
    [priceLimit, market, symbol, name, date],
  )
  // 涨跌停视角只对 A股 生效（港股无涨跌停）
  const effectiveYMode: YMode = market === 'CN' ? yMode : 'adaptive'

  // 美股：数据里出现过的交易日（升序）与每个时段最近一个有数据的交易日。
  // 全览展示最近 N 个交易日连续轴；单时段展示「最近一段」（如盘前时段刚开始时
  // 今天还没有数据，就展示上一个交易日的盘前，而不是空图）。
  const usMeta = useMemo(() => {
    const dates = new Set<string>()
    const latest: Partial<Record<Exclude<UsSessionKey, 'all'>, string>> = {}
    if (market !== 'US') return { days: [] as string[], latest }
    for (const row of data) {
      if (typeof row.ts_ms !== 'number' || !Number.isFinite(row.ts_ms)) continue
      const b = usBucketOfTs(row.ts_ms)
      dates.add(b.tradeDate)
      const cur = latest[b.session]
      if (!cur || b.tradeDate > cur) latest[b.session] = b.tradeDate
    }
    return { days: Array.from(dates).sort(), latest }
  }, [data, market])
  // 美股分时默认展示当前时间对应的时段；若该时段在已加载数据里完全没有记录
  // （如周末/休市日）则回退到全览，避免一打开就是空图
  const autoUsSession = usSessionOfTs(Date.now())
  const usSession: UsSessionKey = market !== 'US'
    ? 'all'
    : (usSessionChoice ?? (
        data.length > 0 && !usMeta.latest[autoUsSession as Exclude<UsSessionKey, 'all'>]
          ? 'all'
          : autoUsSession
      ))
  const usDays = useMemo(
    () => (market === 'US' && usSession === 'all' && usMeta.days.length >= 2 ? usMeta.days : undefined),
    [market, usSession, usMeta],
  )
  const usDaysSet = useMemo(() => new Set(usMeta.days), [usMeta])
  const activeUsDate = market === 'US' && usSession !== 'all'
    ? usMeta.latest[usSession as Exclude<UsSessionKey, 'all'>]
    : undefined

  // 美股：把单股分时当前实际展示的时段同步给外层（分时决策页据此过滤今日信号到当前时段）。
  // 多股同列里每格各自有独立时段，compact 模式不广播，避免互相覆盖。
  const usSessionNotifyRef = useRef('')
  useEffect(() => {
    if (market !== 'US' || compact || !symbol) return
    const key = `${symbol}|${usSession}`
    if (usSessionNotifyRef.current === key) return
    usSessionNotifyRef.current = key
    window.dispatchEvent(
      new CustomEvent('tf-us-session-change', { detail: { symbol, session: usSession } }),
    )
  }, [market, compact, symbol, usSession])

  // 点击的信号若不在当前展示的美股时段内（如盘前信号 vs 默认盘中，紧凑网格无时段页签），
  // 自动切到信号所在时段（该时段非该交易日时回退全览），保证高亮竖线可见。
  const highlightedMark = useMemo(
    () => (market === 'US' ? tradeMarks?.find((m) => m.highlighted) : undefined),
    [market, tradeMarks],
  )
  const highlightedMarkKey = highlightedMark
    ? `${highlightedMark.ts_ms}-${highlightedMark.price}-${highlightedMark.side}`
    : ''
  const autoLocatedMarkRef = useRef('')
  useEffect(() => {
    if (market !== 'US' || !highlightedMark) {
      if (!highlightedMark) autoLocatedMarkRef.current = ''
      return
    }
    if (usMeta.days.length === 0) return
    if (autoLocatedMarkRef.current === highlightedMarkKey) return
    const b = usBucketOfTs(highlightedMark.ts_ms)
    // 信号所属交易日不在已加载数据内时不处理（图上也画不出来）
    if (!usMeta.days.includes(b.tradeDate)) {
      autoLocatedMarkRef.current = highlightedMarkKey
      return
    }
    autoLocatedMarkRef.current = highlightedMarkKey
    const visible = usSession === 'all'
      ? (!usDays || usDays.includes(b.tradeDate))
      : (usSession === b.session && activeUsDate === b.tradeDate)
    if (visible) return
    const sessionKey = b.session as Exclude<UsSessionKey, 'all'>
    setUsSessionChoice(usMeta.latest[sessionKey] === b.tradeDate ? sessionKey : 'all')
    // 仅在点中新的信号（或数据首次就绪）时定位；之后用户手动切页签/轮询不抢回
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [highlightedMarkKey, market, usMeta])

  // 美股切到单个时段时只展示「最近一段」该时段数据；该时段完全没有数据时保持空图
  const displayData = useMemo(() => {
    if (market !== 'US') return data
    if (usSession === 'all') {
      if (!usDays) return data
      return data.filter((row) => typeof row.ts_ms === 'number' && Number.isFinite(row.ts_ms) && usDaysSet.has(usTradeDateOfTs(row.ts_ms)))
    }
    if (!activeUsDate) return []
    return data.filter((row) => {
      if (typeof row.ts_ms !== 'number' || !Number.isFinite(row.ts_ms)) return false
      const b = usBucketOfTs(row.ts_ms)
      return b.session === usSession && b.tradeDate === activeUsDate
    })
  }, [data, market, usSession, usDays, usDaysSet, activeUsDate])
  const displayMarks = useMemo(() => {
    if (market !== 'US') {
      // A股/港股单日分时：只保留与图表日期同交易日的标记，避免历史信号
      // 在相同钟面位置被画到今天的分时上
      if (!date || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return tradeMarks
      return (tradeMarks ?? []).filter((m) => Number.isFinite(m.ts_ms) && cnTradeDateOfTs(m.ts_ms) === date)
    }
    return (tradeMarks ?? []).filter((m) => {
      if (!Number.isFinite(m.ts_ms)) return false
      if (usSession === 'all') {
        return !usDays || usDaysSet.has(usTradeDateOfTs(m.ts_ms))
      }
      if (!activeUsDate) return false
      const b = usBucketOfTs(m.ts_ms)
      return b.session === usSession && b.tradeDate === activeUsDate
    })
  }, [tradeMarks, market, usSession, usDays, usDaysSet, activeUsDate, date])
  dataRef.current = displayData
  // 展示区间内无成交量（如美股盘前/夜盘免费源累计量不变 → 分钟增量为 0）：
  // 均价线改用快照价算术累计均值近似（仍是黄线，可观察相对盘前均价强弱），并在量区提示
  const hasDisplayVolume = displayData.some((row) => Number(row.volume) > 0)
  const effectiveShowAvg = showAvgLine
  const avgPrices = useMemo(() => {
    if (tickMode && displayData.length > 0 && !hasDisplayVolume) {
      const out: number[] = []
      let sum = 0
      let cnt = 0
      let segDate = ''
      for (const row of displayData) {
        const d = typeof row.ts_ms === 'number' && Number.isFinite(row.ts_ms) ? usTradeDateOfTs(row.ts_ms) : ''
        if (cnt > 0 && d !== segDate) {
          sum = 0
          cnt = 0
        }
        segDate = d
        sum += row.close
        cnt += 1
        out.push(sum / cnt)
      }
      return out
    }
    // 美股多日全览：均价线（日内累计成交额/成交量）按交易日分段重置，不能跨日累计
    if (market === 'US' && usSession === 'all' && displayData.length > 0) {
      const out: number[] = []
      let seg: MinuteKlineRow[] = []
      let segDate = ''
      const flush = () => {
        if (seg.length > 0) out.push(...computeIntradayAverage(seg))
        seg = []
      }
      for (const row of displayData) {
        const d = typeof row.ts_ms === 'number' && Number.isFinite(row.ts_ms) ? usTradeDateOfTs(row.ts_ms) : ''
        if (seg.length > 0 && d !== segDate) flush()
        segDate = d
        seg.push(row)
      }
      flush()
      return out
    }
    return computeIntradayAverage(displayData)
  }, [displayData, market, usSession, tickMode, hasDisplayVolume])
  const priceDecimals = useMemo(() => inferPriceDecimals([
    ...data.flatMap((r) => [r.open, r.high, r.low, r.close]),
    prevClose,
    currentPrice,
    ...(priceLines?.map((l) => l.value) ?? []),
  ]), [data, prevClose, currentPrice, priceLines])
  // times = 全日时间轴（连续交易分钟槽位, 午休不占位）。tick 模式下也用全日时间轴，
  // 让 closes 数组中"未发生分钟点"保持 null，配合 connectNulls:false + areaStyle:undefined，
  // echarts 只画已发生的点，新数据从左往右逐步增长。
  const times = useMemo(
    () => (market === 'US'
      ? []
      : market === 'HK'
        ? categoryAxis('HK', false).times
        : (showCallAuction ? FULL_DAY_TIMES_WITH_CALL : FULL_DAY_TIMES)),
    [market, showCallAuction],
  )
  // 分时轴规格：tick 数据位置换算、刻度、十字光标标签共用同一份 spec（含多日/单时段信息）
  const spec = useMemo(
    () => tickSpec(
      market,
      times.length > 0 && times[0] === '09:15',
      displayData[0]?.ts_ms ?? data[0]?.ts_ms ?? Date.now(),
      usSession,
      usDays,
    ),
    [market, times, displayData, data, usSession, usDays],
  )

  // 分时线颜色：基于最新价 vs 昨收
  const lastClose = displayData.length > 0 ? displayData[displayData.length - 1].close : null
  const lineIsUp = lastClose != null && prevClose != null ? lastClose > prevClose : true
  const lineIsFlat = lastClose != null && prevClose != null ? lastClose === prevClose : false
  const lineColor = lineIsFlat ? '#A1A1AA' : lineIsUp ? '#C74040' : '#2D9B65'
  const areaFill = lineIsFlat ? 'rgba(180,180,190,0.40)' : lineIsUp ? 'rgba(199,64,64,0.40)' : 'rgba(34,197,94,0.40)'

  useEffect(() => {
    setUsSessionChoice(null)
  }, [symbol, date])

  useEffect(() => {
    setInfoIdx(displayData.length - 1)
  }, [displayData.length])

  useEffect(() => {
    const el = containerRef.current
    if (!el) return

    let chart = chartRef.current
    if (!chart) {
      chart = echarts.init(el, undefined, { renderer: 'canvas' })
      chartRef.current = chart
      // 强制 canvas 使用十字光标，覆盖 ECharts 默认的 pointer
      const forceCursor = () => {
        const canvases = el.querySelectorAll('canvas')
        canvases.forEach(c => {
          // 值未变时跳过写操作，避免触发 MutationObserver 反馈循环
          if (c.style.cursor !== 'crosshair') c.style.setProperty('cursor', 'crosshair', 'important')
        })
      }
      forceCursor()
      // MutationObserver: ECharts 内部可能重建/修改 canvas 属性，持续强制 cursor
      const mo = new MutationObserver(forceCursor)
      mo.observe(el, { childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'class'] })
      moRef.current = mo
      roRef.current = new ResizeObserver(() => {
        chart!.resize()
        forceCursor()
      })
      roRef.current.observe(el)

      chart.on('updateAxisPointer', (event: any) => {
        const axesInfo = event.axesInfo
        if (!axesInfo) return
        for (const info of Object.values(axesInfo)) {
          const val = (info as any)?.value
          if (val == null) continue
          const d = dataRef.current
          if (tickModeRef.current) {
            // 压缩交易分钟轴：info.value 是压缩位置而非毫秒时间戳，
            // 按「已交易分钟」找最近的数据行（数据 ≤ 全天分钟数，线性扫描即可）
            if (typeof val !== 'number' || !Number.isFinite(val)) continue
            const xs = rowXsRef.current
            let nearest = -1
            let nearestDiff = Infinity
            for (let i = 0; i < xs.length; i++) {
              const diff = Math.abs(xs[i] - val)
              if (diff < nearestDiff) {
                nearestDiff = diff
                nearest = i
              }
            }
            if (nearest >= 0) {
              setInfoIdx(nearest)
              onPriceHoverRef.current?.(d[nearest].close)
            }
            return
          }
          const fullDayIdx = typeof val === 'number' ? val : -1
          if (fullDayIdx >= 0) {
            const dataIdx = fullDayToDataIdx.current.get(fullDayIdx) ?? -1
            setInfoIdx(dataIdx)
            if (dataIdx >= 0 && dataIdx < d.length) {
              onPriceHoverRef.current?.(d[dataIdx].close)
            }
            return
          }
        }
      })

      chart.on('globalout', () => {
        onPriceHoverRef.current?.(null)
      })

      const handlePriceDoubleClick = (event: { offsetX: number; offsetY: number }) => {
        const pixel: [number, number] = [event.offsetX, event.offsetY]
        if (!chart!.containPixel({ gridIndex: 0 }, pixel)) return
        const coordinate = chart!.convertFromPixel({ xAxisIndex: 0, yAxisIndex: 0 }, pixel)
        const clickedPrice = Array.isArray(coordinate) ? Number(coordinate[1]) : NaN
        const latestPrice = currentPriceRef.current ?? dataRef.current[dataRef.current.length - 1]?.close
        if (Number.isFinite(clickedPrice) && clickedPrice > 0 && Number.isFinite(latestPrice) && latestPrice > 0) {
          onPriceDoubleClickRef.current?.(clickedPrice, latestPrice)
        }
      }
      priceDoubleClickHandlerRef.current = handlePriceDoubleClick
      chart.getZr().on('dblclick', handlePriceDoubleClick)
    }

    if (displayData.length > 0) {
      // tick 模式 hover 用: 每行的压缩交易分钟位置（与 buildTickOption 同口径）
      rowXsRef.current = displayData.map((row) => tickRowX(row, spec))
      // 构建全日索引 → 数据索引 的映射（基于当前 times 数组）
      const timeIndexMap = new Map(times.map((t, i) => [t, i]))
      const mapping = new Map<number, number>()
      for (let i = 0; i < displayData.length; i++) {
        const timeKey = formatMinuteTime(displayData[i].datetime)
        const fullDayIdx = timeIndexMap.get(timeKey)
        if (fullDayIdx !== undefined) {
          mapping.set(fullDayIdx, i)
        }
      }
      fullDayToDataIdx.current = mapping

      chart.setOption(buildOption(displayData, prevClose, avgPrices, lineColor, areaFill, effectiveYMode, ct, effectivePriceLimit, showLimitLines, effectiveShowAvg, priceLines, times, tickMode, currentPrice, displayMarks, market, priceDecimals, spec), true)
    } else {
      rowXsRef.current = []
      fullDayToDataIdx.current = new Map()
      chart.clear()
    }
  }, [displayData, displayMarks, prevClose, lineColor, areaFill, effectiveYMode, ct, effectivePriceLimit, showLimitLines, effectiveShowAvg, priceLines, times, tickMode, currentPrice, market, priceDecimals, spec])

  useEffect(() => {
    return () => {
      chartRef.current?.off('updateAxisPointer')
      chartRef.current?.off('globalout')
      if (priceDoubleClickHandlerRef.current) {
        chartRef.current?.getZr().off('dblclick', priceDoubleClickHandlerRef.current)
      }
      moRef.current?.disconnect()
      roRef.current?.disconnect()
      chartRef.current?.dispose()
      chartRef.current = null
      moRef.current = null
      roRef.current = null
    }
  }, [])

  const d = infoIdx >= 0 && infoIdx < displayData.length ? displayData[infoIdx] : null
  const avg = d != null ? avgPrices[infoIdx] : null
  const chg = d && prevClose != null ? d.close - prevClose : null
  const isUp = chg != null ? chg > 0 : true
  const isFlat = chg != null ? chg === 0 : false
  const priceClr = isFlat ? '#A1A1AA' : isUp ? '#C74040' : '#2D9B65'
  const chgPct = d && prevClose != null && prevClose > 0
    ? (d.close - prevClose) / prevClose * 100
    : null
  const usTabsHeight = market === 'US' ? 24 : 0
  // 头部区（时段页签/竞价与Y轴切换/两行 OHLC 信息）实际高度：
  // 画布高度 = 容器高度 - 头部高度，保证图表严格填满传入的 height，不溢出也不留白
  const headerRef = useRef<HTMLDivElement>(null)
  const [headerHeight, setHeaderHeight] = useState(compact ? 0 : 42 + (market === 'US' ? 24 : 0))
  useEffect(() => {
    if (compact) {
      setHeaderHeight(0)
      return
    }
    const el = headerRef.current
    if (!el) return
    const measure = () => {
      const h = el.offsetHeight
      if (h > 0) setHeaderHeight((prev) => (prev === h ? prev : h))
    }
    measure()
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [market, showLimitLines, compact])
  const showNoVolumeHint = tickMode && displayData.length > 0 && !hasDisplayVolume

  return (
    <div className="w-full">
      <div ref={headerRef}>
      {/* 美股时段切换: 全览 / 盘前 / 盘中 / 盘后 / 夜盘；默认选中当前时间对应时段，选中时段无数据时图表留空 */}
      {!compact && market === 'US' && (
        <div className="flex items-center px-1 pb-1" style={{ height: usTabsHeight }}>
          <div className="inline-flex items-center rounded bg-elevated overflow-hidden">
            {US_SESSION_TABS.map((tab) => {
              const latest = tab.key === 'all'
                ? undefined
                : usMeta.latest[tab.key as Exclude<UsSessionKey, 'all'>]
              return (
                <button
                  key={tab.key}
                  type="button"
                  onClick={() => {
                    setUsSessionChoice(tab.key)
                    if (usSessionChoiceKey) {
                      try {
                        localStorage.setItem(usSessionChoiceKey, tab.key)
                      } catch {
                        // ignore
                      }
                    }
                  }}
                  title={latest ? `${tab.label} · ${latest}` : tab.label}
                  className={`px-2.5 py-0.5 text-[10px] font-mono cursor-pointer transition-colors border-l border-border/40 first:border-l-0 ${
                    usSession === tab.key
                      ? 'bg-accent/20 text-accent'
                      : 'text-muted hover:text-secondary'
                  }`}
                >
                  {tab.label}
                  {latest && (
                    <span className="ml-0.5 opacity-70">{mmddOfDate(latest)}</span>
                  )}
                </button>
              )
            })}
          </div>
        </div>
      )}
      {/* 按钮行: 左侧「显示竞价」切换，右侧 Y 轴模式切换（美股无竞价/涨跌停，不展示） */}
      {!compact && showLimitLines && market === 'CN' && <div className="flex items-center justify-between px-1 pb-0.5">
        <button
          onClick={() => setShowCallAuction(v => !v)}
          className={`px-2.5 py-0.5 text-[10px] font-mono cursor-pointer transition-colors rounded border ${
            showCallAuction
              ? 'bg-accent/20 text-accent border-accent/40'
              : 'text-muted hover:text-secondary bg-elevated border-border/40'
          }`}
          title="集合竞价段 9:15-9:29，默认隐藏"
        >
          {showCallAuction ? '竞价 ✓' : '竞价'}
        </button>
        <div className="inline-flex items-center rounded bg-elevated overflow-hidden">
          <button
            onClick={() => setYMode('adaptive')}
            className={`px-2.5 py-0.5 text-[10px] font-mono cursor-pointer transition-colors ${
              yMode === 'adaptive'
                ? 'bg-accent/20 text-accent'
                : 'text-muted hover:text-secondary'
            }`}
          >
            自适应
          </button>
          <div className="w-px h-3 bg-border/40" />
          <button
            onClick={() => setYMode('limit')}
            className={`px-2.5 py-0.5 text-[10px] font-mono cursor-pointer transition-colors ${
              yMode === 'limit'
                ? 'bg-accent/20 text-accent'
                : 'text-muted hover:text-secondary'
            }`}
          >
            涨跌停
          </button>
        </div>
      </div>}
      {!compact && <div style={{ backgroundColor: ct.infoBarBg }}>
        {/* 第一行: 日期 + OHLC */}
        <div className="flex items-center gap-x-2 px-2 font-mono text-[11px] select-none flex-wrap" style={{ height: 20 }}>
          {!d && <span className="text-muted">—</span>}
          {d && (
            <>
              <span className="text-muted">
                {market === 'US' && typeof d.ts_ms === 'number' && Number.isFinite(d.ts_ms)
                  ? usTradeDateOfTs(d.ts_ms)
                  : date}
              </span>
              <span className="text-muted">北京</span>
              <span className="text-secondary">{formatMinuteTime(d.datetime)}</span>
              {market === 'US' && typeof d.ts_ms === 'number' && Number.isFinite(d.ts_ms) && (
                <>
                  <span className="text-muted">美东</span>
                  <span className="text-secondary">{etTimeLabelOfTs(d.ts_ms)} ET</span>
                </>
              )}
              <span className="text-muted">开</span>
              <span style={{ color: priceClr }}>{d.open.toFixed(priceDecimals)}</span>
              <span className="text-muted">高</span>
              <span style={{ color: priceClr }}>{d.high.toFixed(priceDecimals)}</span>
              <span className="text-muted">低</span>
              <span style={{ color: priceClr }}>{d.low.toFixed(priceDecimals)}</span>
              <span className="text-muted">收</span>
              <span style={{ color: priceClr }} className="font-semibold">{d.close.toFixed(priceDecimals)}</span>
              {chgPct != null && (
                <>
                  <span className="text-muted">涨跌幅</span>
                  <span style={{ color: priceClr }}>{chgPct > 0 ? '+' : ''}{chgPct.toFixed(2)}%</span>
                </>
              )}
            </>
          )}
        </div>
        {/* 第二行: 价格+均价+量+额 */}
        <div className="flex items-center gap-x-4 px-2 font-mono text-[11px] select-none" style={{ height: 20 }}>
          {d && (
            <>
              <span className="flex items-center gap-x-1">
                <span style={{ display: 'inline-block', width: 14, height: 2, background: priceClr }} />
                <span style={{ color: priceClr }}>{d.close.toFixed(priceDecimals)}</span>
              </span>
              {effectiveShowAvg && <span className="flex items-center gap-x-1">
                <span style={{ display: 'inline-block', width: 14, height: 2, background: THEME.avgLine }} />
                <span style={{ color: THEME.avgLine }}>{avg?.toFixed(priceDecimals)}</span>
              </span>}
              <span className="text-muted">量</span>
              <span className="text-secondary">{formatVolumeCN(d.volume)}</span>
              <span className="text-muted">额</span>
              <span className="text-secondary">{fmtAmt(d.amount)}</span>
            </>
          )}
        </div>
      </div>}
      </div>
      <div className="relative">
        <div ref={containerRef} className="w-full" style={{ height: Math.max(80, height - headerHeight), cursor: 'crosshair' }} />
        {showNoVolumeHint && (
          <div
            className="pointer-events-none absolute flex items-center justify-center text-[11px] text-muted"
            style={{ left: 60, right: 55, top: '69%', bottom: 20 }}
          >
            {market === 'US' ? '当前时段免费行情源未提供成交量' : '暂无成交量数据'}
          </div>
        )}
        {market === 'US' && usSession !== 'all' && data.length > 0 && displayData.length === 0 && (
          <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center gap-1 text-xs text-muted">
            <span>
              {US_SESSION_TABS.find((t) => t.key === usSession)?.label}时段暂无数据
            </span>
            <span className="text-[10px] opacity-70">
              已加载最近 {usMeta.days.slice(-3).map((d) => mmddOfDate(d)).join('、')} 行情；可切换到「全览」查看其他时段
            </span>
          </div>
        )}
      </div>
    </div>
  )
}
