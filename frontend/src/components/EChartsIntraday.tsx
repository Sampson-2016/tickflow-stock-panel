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
  compressMinute,
  decompressMinute,
  etMinutesOfTs,
  etTimeLabelOfTs,
  marketOf,
  tickSpec,
  usSessionContains,
  usSessionLabelOfTs,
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
  return (
    `<div style="min-width:150px;font-family:'JetBrains Mono',monospace;font-size:11px">` +
    `<div style="margin-bottom:4px;font-weight:600">${time}</div>` +
    line('价格', row.close.toFixed(priceDecimals), color) +
    line('涨跌幅', pctText, color) +
    (showAvg && avg != null && Number.isFinite(avg) ? line('均价', avg.toFixed(priceDecimals), THEME.avgLine) : '') +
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
  const minute = spec.useEastern && typeof row.ts_ms === 'number'
    ? etMinutesOfTs(row.ts_ms)
    : beijingMinutesOfDay(row.datetime)
  return compressMinute(minute, spec)
}

function tickTsX(ts: number, spec: MarketSpec): number {
  if (spec.useEastern) return compressMinute(etMinutesOfTs(ts), spec)
  const d = new Date(ts)
  return compressMinute(d.getHours() * 60 + d.getMinutes() + d.getSeconds() / 60, spec)
}

function buildTickOption(
  data: MinuteKlineRow[],
  prevClose: number | undefined,
  avgPrices: number[],
  lineColor: string,
  areaColor: string,
  _yMode: YMode,
  ct: ChartTheme,
  spec: MarketSpec,
  _priceLimit?: PriceLimitInfo,
  _showLimitLines = true,
  showAvgLine = true,
  priceLines: Props['priceLines'] = [],
  tradeMarks: IntradayTradeMark[] = [],
  priceDecimals = 2,
  usSession: UsSessionKey = 'all',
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

  // Y 轴范围: 有昨收时按「日内最小涨跌幅-1% ~ 最大涨跌幅+1%」(含 0% 昨收基准线),
  // 左价格轴与右百分比轴共用同一刻度段, 网格线严格对齐; 无昨收回退到原自适应范围
  const pctAxis = (() => {
    if (!prevClose || prevClose <= 0 || !Number.isFinite(prevClose) || data.length === 0) return null
    const pcts: number[] = [0] // 0% = 昨收基准线, 保证 markLine 可见
    for (const row of data) {
      if (Number.isFinite(row.close)) pcts.push((row.close - prevClose) / prevClose * 100)
    }
    for (const a of avgPrices) {
      if (a != null && Number.isFinite(a)) pcts.push((a - prevClose) / prevClose * 100)
    }
    const lo = Math.min(...pcts) - 1
    const hi = Math.max(...pcts) + 1
    return {
      lo,
      hi,
      priceMin: prevClose * (1 + lo / 100),
      priceMax: prevClose * (1 + hi / 100),
    }
  })()

  let yMinAdj: number
  let yMaxAdj: number
  if (pctAxis) {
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

  // 涨跌停 markLine（仅在 limit 模式下显示，与 buildOption 行为一致）
  const markLineData = buildPriceMarkLines(prevClose, priceLines, ct.crosshair, ct.text, ct.tooltipBg)

  // 美股全览：用极淡底色区分盘前/盘中/盘后/夜盘；单时段视图不需要分段
  const sessionMarkArea = spec.useEastern && usSession === 'all' ? {
    silent: true,
    label: {
      show: true,
      position: 'insideTop',
      color: ct.text,
      fontSize: 9,
      opacity: 0.65,
    },
    data: [
      [{ xAxis: 0, name: '盘前', itemStyle: { color: 'rgba(148,163,184,0.06)' } }, { xAxis: 330 }],
      [{ xAxis: 330, name: '盘中', itemStyle: { color: 'rgba(59,130,246,0.05)' } }, { xAxis: 720 }],
      [{ xAxis: 720, name: '盘后', itemStyle: { color: 'rgba(148,163,184,0.06)' } }, { xAxis: 960 }],
      [{ xAxis: 960, name: '夜盘', itemStyle: { color: 'rgba(139,92,246,0.06)' } }, { xAxis: 1440 }],
    ],
  } : undefined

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
        // 有昨收时左右轴各分 5 段, 网格线严格对齐
        interval: pctAxis ? (yMaxAdj - yMinAdj) / 5 : undefined,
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
        splitArea: { show: false },
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { lineStyle: { color: ct.grid } },
        // 成交量轴刻度按 万/亿 手格式化，避免出现 300000002 这种原始长数字
        axisPointer: {
          label: { formatter: (params: any) => formatVolumeCN(params?.value) },
        },
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => formatVolumeCN(v),
        },
      },
      // 右侧百分比轴: 与左侧价格轴同范围, 刻度即涨跌幅。
      // 注意必须追加在数组末尾(yAxisIndex 2): 成交量 series 固定引用 yAxisIndex 1,
      // 插在中间会把成交量轴挤到 2 导致 xAxis/yAxis grid 不一致, setOption 抛错
      ...(pctAxis ? [{
        type: 'value' as const,
        position: 'right' as const,
        gridIndex: 0,
        min: pctAxis.lo,
        max: pctAxis.hi,
        interval: (pctAxis.hi - pctAxis.lo) / 5,
        splitArea: { show: false },
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
        axisPointer: {
          label: {
            formatter: (params: any) => {
              const v = params?.value
              return typeof v === 'number' && Number.isFinite(v) ? `${v >= 0 ? '+' : ''}${v.toFixed(2)}%` : ''
            },
          },
        },
        axisLabel: {
          color: ct.text,
          fontSize: 10,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`,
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

function buildOption(data: MinuteKlineRow[], prevClose: number | undefined, avgPrices: number[], lineColor: string, areaColor: string, yMode: YMode, ct: ChartTheme, priceLimit?: PriceLimitInfo, showLimitLines = true, showAvgLine = true, priceLines: Props['priceLines'] = [], times: string[] = FULL_DAY_TIMES, tickMode: boolean = false, currentPrice?: number, tradeMarks?: IntradayTradeMark[], market: Market = 'CN', priceDecimals = 2, usSession: UsSessionKey = 'all'): EChartsOption {
  if (tickMode) {
    // 从 times 推断 showCallAuction：times[0] === "09:15" 表示含集合竞价段
    const showCallAuction = times.length > 0 && times[0] === '09:15'
    return buildTickOption(data, prevClose, avgPrices, lineColor, areaColor, yMode, ct, tickSpec(market, showCallAuction, data[0]?.ts_ms, usSession), priceLimit, showLimitLines, showAvgLine, priceLines, tradeMarks, priceDecimals, usSession)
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
  let maxDiff = 0
  if (isValidPrice(prevClose) && data.length > 0) {
    const priceArrays = showAvgLine ? [closes, highs, lows, avgData] : [closes, highs, lows]
    for (const arr of priceArrays) {
      for (const v of arr) {
        if (!isValidPrice(v)) continue
        const diff = Math.abs(v - prevClose)
        if (diff > maxDiff) maxDiff = diff
      }
    }

    const monitoredDiff = priceLines.reduce((largest, line) => (
      Number.isFinite(line.value) && line.value > 0
        ? Math.max(largest, Math.abs(line.value - prevClose))
        : largest
    ), 0) * 1.05

    if (showLimitLines && yMode === 'limit') {
      const { limitUp, limitDown } = getLimitPrices(prevClose, priceLimit)
      const limitDiffUp = limitUp - prevClose
      const limitDiffDown = prevClose - limitDown
      const limitDiff = Math.max(limitDiffUp, limitDiffDown)
      // 涨跌停模式: Y 轴按实际涨跌停价
      maxDiff = Math.max(limitDiff, monitoredDiff)
      yMin = prevClose - maxDiff
      yMax = prevClose + maxDiff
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
      // 自适应模式: Y 轴按实际涨跌幅对称, 但不超出实际涨跌停范围
      if (showLimitLines) {
        const { limitUp, limitDown } = getLimitPrices(prevClose, priceLimit)
        const limitDiff = Math.max(limitUp - prevClose, prevClose - limitDown)
        maxDiff = Math.min(maxDiff, limitDiff)
      }
      if (!showLimitLines && maxDiff > 0) {
        maxDiff *= 1.1
      }
      // 至少保证一个可视范围 (防止数据平时 maxDiff=0)。指数不使用涨跌停范围，最小范围要更紧，否则低波动指数会被压成横线。
      const minDiff = showLimitLines ? prevClose * 0.01 : prevClose * 0.001
      if (maxDiff < minDiff) maxDiff = minDiff
      maxDiff = Math.max(maxDiff, monitoredDiff)
      yMin = prevClose - maxDiff
      yMax = prevClose + maxDiff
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
        interval: maxDiff || undefined,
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
        interval: maxDiff || undefined,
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
  const [usSession, setUsSession] = useState<UsSessionKey>('all')
  const ct = useChartTheme()
  // 市场交易时段轴: 港股 9:30-12:00/13:00-16:00, 美股按美东分时段, 其余按 A股 (含可选竞价段)
  const market = marketOf(symbol)
  // 美股切到单个时段时只展示该时段数据；无数据就保持空图，不回退到其他时段
  const displayData = useMemo(
    () => (market === 'US' && usSession !== 'all'
      ? data.filter((row) => typeof row.ts_ms === 'number' && usSessionContains(row.ts_ms, usSession))
      : data),
    [data, market, usSession],
  )
  const displayMarks = useMemo(
    () => (market === 'US' && usSession !== 'all'
      ? (tradeMarks ?? []).filter((m) => usSessionContains(m.ts_ms, usSession))
      : tradeMarks),
    [tradeMarks, market, usSession],
  )
  dataRef.current = displayData
  const avgPrices = useMemo(() => computeIntradayAverage(displayData), [displayData])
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

  // 分时线颜色：基于最新价 vs 昨收
  const lastClose = displayData.length > 0 ? displayData[displayData.length - 1].close : null
  const lineIsUp = lastClose != null && prevClose != null ? lastClose > prevClose : true
  const lineIsFlat = lastClose != null && prevClose != null ? lastClose === prevClose : false
  const lineColor = lineIsFlat ? '#A1A1AA' : lineIsUp ? '#C74040' : '#2D9B65'
  const areaFill = lineIsFlat ? 'rgba(180,180,190,0.40)' : lineIsUp ? 'rgba(199,64,64,0.40)' : 'rgba(34,197,94,0.40)'

  useEffect(() => {
    setUsSession('all')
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
      const spec = tickSpec(market, times[0] === '09:15', displayData[0]?.ts_ms, usSession)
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

      chart.setOption(buildOption(displayData, prevClose, avgPrices, lineColor, areaFill, yMode, ct, priceLimit, showLimitLines, showAvgLine, priceLines, times, tickMode, currentPrice, displayMarks, market, priceDecimals, usSession), true)
    } else {
      rowXsRef.current = []
      fullDayToDataIdx.current = new Map()
      chart.clear()
    }
  }, [displayData, displayMarks, prevClose, lineColor, areaFill, yMode, ct, priceLimit, showLimitLines, showAvgLine, priceLines, times, tickMode, currentPrice, market, priceDecimals, usSession])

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

  return (
    <div className="w-full">
      {/* 美股时段切换: 全览 / 盘前 / 盘中 / 盘后 / 夜盘；选中时段无数据时图表留空 */}
      {market === 'US' && (
        <div className="flex items-center px-1 pb-1" style={{ height: usTabsHeight }}>
          <div className="inline-flex items-center rounded bg-elevated overflow-hidden">
            {US_SESSION_TABS.map((tab) => (
              <button
                key={tab.key}
                type="button"
                onClick={() => setUsSession(tab.key)}
                className={`px-2.5 py-0.5 text-[10px] font-mono cursor-pointer transition-colors border-l border-border/40 first:border-l-0 ${
                  usSession === tab.key
                    ? 'bg-accent/20 text-accent'
                    : 'text-muted hover:text-secondary'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>
        </div>
      )}
      {/* 按钮行: 左侧「显示竞价」切换，右侧 Y 轴模式切换（美股无竞价/涨跌停，不展示） */}
      {showLimitLines && market !== 'US' && <div className="flex items-center justify-between px-1 pb-0.5">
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
      <div style={{ backgroundColor: ct.infoBarBg }}>
        {/* 第一行: 日期 + OHLC */}
        <div className="flex items-center gap-x-2 px-2 font-mono text-[11px] select-none flex-wrap" style={{ height: 20 }}>
          {!d && <span className="text-muted">—</span>}
          {d && (
            <>
              {date && <span className="text-muted">{date}</span>}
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
              {showAvgLine && <span className="flex items-center gap-x-1">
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
      </div>
      <div ref={containerRef} className="w-full" style={{ height: Math.max(80, height - 42 - usTabsHeight), cursor: 'crosshair' }} />
    </div>
  )
}
