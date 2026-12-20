/**
 * 人气榜汇总 —— 多源热榜聚合页 (二开扩展, 路由 /hotlist)。
 *
 * 数据全部来自后端 `GET /api/custom/hotlist/snapshot`: 后端抓同花顺 24h/1h、
 * 东财人气榜、雪球热股榜与同花顺概念板块榜并完成聚合, 这里只做排序/筛选/展开/导出。
 *
 * 口径: change_pct 为小数制, 统一用 lib/format 的 fmtPct / priceColorClass 展示。
 */
import { useMemo, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertTriangle,
  Download,
  Flame,
  Pause,
  Play,
  RefreshCw,
  Search,
  Wrench,
} from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { cn } from '@/lib/cn'
import { fmtPct, priceColorClass } from '@/lib/format'
import type { HotListEntry, HotPlateRow, HotStockRow } from '@/lib/api'
import { useHotList } from './useHotList'
import { Dots, RankBadge, ScoreBar, StatCard, Tag, TipLayer, useTip } from './hotlist-ui'

type TabId = 'comp' | 'reson' | 'diverge' | 'plate' | 'each' | 'about'
type FilterId = 'all' | 'limit' | 'up' | 'down' | 'reson'
type SortKey =
  | 'rank'
  | 'name'
  | 'score'
  | 'appear'
  | 'best'
  | 'avg'
  | 'sd'
  | 'consensus'
  | 'pct'
  | 'concepts'
  | 'hot'
  | 'bar'

const TABS: { id: TabId; label: string }[] = [
  { id: 'comp', label: '综合热度榜' },
  { id: 'reson', label: '多榜共振' },
  { id: 'diverge', label: '榜单分歧' },
  { id: 'plate', label: '概念板块' },
  { id: 'each', label: '分榜明细' },
  { id: 'about', label: '说明' },
]

const FILTERS: { id: FilterId; label: string }[] = [
  { id: 'all', label: '全部' },
  { id: 'limit', label: '涨停' },
  { id: 'up', label: '上涨' },
  { id: 'down', label: '下跌' },
  { id: 'reson', label: '多榜共振' },
]

const DEFAULT_SORT: Record<TabId, { key: SortKey; dir: 1 | -1 }> = {
  comp: { key: 'score', dir: -1 },
  reson: { key: 'appear', dir: -1 },
  diverge: { key: 'sd', dir: -1 },
  plate: { key: 'rank', dir: 1 },
  each: { key: 'rank', dir: 1 },
  about: { key: 'score', dir: -1 },
}

/** 这些列默认升序更符合直觉 (名次越小越好 / 文本按拼音)。 */
const ASC_BY_DEFAULT = new Set<SortKey>(['rank', 'name', 'best', 'avg', 'sd', 'concepts', 'hot'])

const TIPS: Partial<Record<SortKey, string>> = {
  rank: '当前排序下的序号。点表头可在升序 / 降序之间切换。',
  name: '左侧是代码(点击打开个股详情)，右侧是名称(点击展开各榜名次)。把鼠标停在名称上，可看它在各个榜单里的具体名次。',
  score:
    '热度分 = Σ(该榜权重 × 名次位置系数)，归一化到 0–100。100 为当前全池最高。权重：同花顺24h 40%、东财 40%、同花顺1h 10%、雪球 10%。',
  appear: '上榜数：这只票在当前可用榜单中出现的个数。点阵每格代表一个榜单，亮起即上榜。',
  best: '最佳名次：在所有上榜的榜单里取得的最好位次，数字越小越靠前。',
  avg: '平均名次：所有上榜榜单名次的算术平均，用来衡量整体位次高低。',
  sd: '名次标准差：越大说明各站给的位次越不一致。',
  consensus: '共识度 = 100 / (1 + 名次标准差/7)。100 表示各站位次几乎一致(真热度)，数值低说明平台之间分歧大。',
  pct: '涨跌幅：取各源快照的中位数。同一只票在不同站点抓取时点不同会有差异，展开详情可看多源区间。',
  concepts: '概念标签：来自同花顺的概念归属，可用来找同题材共振(例如多只热度股都带「CPO」)。',
  hot: '热度标记：同花顺对板块给出的「连续N天上榜」「N家涨停」等标签。',
  bar: '强度条：按该行数值相对全池最大值归一化，仅用于视觉比较。',
}

interface Row {
  symbol: string
  name: string
  score: number
  raw: number
  appear: number
  best: number | null
  avg: number | null
  sd: number
  consensus: number
  pct: number | null
  concepts: string[]
  limitUp: boolean
  limitDown: boolean
  stock: HotStockRow
}

function toRow(stock: HotStockRow): Row {
  return {
    symbol: stock.symbol,
    name: stock.name,
    score: stock.score,
    raw: stock.raw,
    appear: stock.appear,
    best: stock.best,
    avg: stock.avg,
    sd: stock.sd,
    consensus: stock.consensus,
    pct: stock.change_pct,
    concepts: stock.concepts,
    limitUp: stock.limit_up,
    limitDown: stock.limit_down,
    stock,
  }
}

function sortValue(row: Row, key: SortKey): number | string | null {
  switch (key) {
    case 'rank':
      return row.raw
    case 'name':
      return row.name || row.symbol
    case 'score':
      return row.score
    case 'appear':
      return row.appear
    case 'best':
      return row.best
    case 'avg':
      return row.avg
    case 'sd':
      return row.sd
    case 'consensus':
      return row.consensus
    case 'pct':
      return row.pct
    case 'concepts':
      return row.concepts.join(' ')
    default:
      return null
  }
}

function plateValue(plate: HotPlateRow, key: SortKey): number | string | null {
  switch (key) {
    case 'rank':
      return plate.rank
    case 'name':
      return plate.name
    case 'pct':
      return plate.change_pct
    case 'hot':
      return plate.hot_tag
    case 'bar':
      return plate.change_pct == null ? null : Math.abs(plate.change_pct)
    default:
      return null
  }
}

/** 空值永远排在后面, 不随升降序翻转。 */
function compareValues(a: number | string | null, b: number | string | null, dir: 1 | -1): number {
  if (a == null && b == null) return 0
  if (a == null) return 1
  if (b == null) return -1
  if (typeof a === 'string' || typeof b === 'string') {
    return String(a).localeCompare(String(b)) * dir
  }
  return (a - b) * dir
}

function matches(row: Row, filter: FilterId, q: string, listCount: number): boolean {
  if (filter === 'limit' && !row.limitUp) return false
  if (filter === 'up' && !(row.pct != null && row.pct > 1e-5)) return false
  if (filter === 'down' && !(row.pct != null && row.pct < -1e-5)) return false
  if (filter === 'reson' && row.appear < Math.max(2, listCount - 1)) return false
  if (q) {
    const key = q.toLowerCase()
    return (
      row.name.toLowerCase().includes(key) ||
      row.symbol.toLowerCase().includes(key) ||
      row.concepts.some(c => c.toLowerCase().includes(key))
    )
  }
  return true
}

function downloadCsv(filename: string, head: string[], rows: (string | number)[][]) {
  const csv =
    '\ufeff' +
    [head, ...rows]
      .map(row => row.map(v => `"${String(v).replace(/"/g, '""')}"`).join(','))
      .join('\r\n')
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }))
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
}

function stockTip(row: Row, lists: HotListEntry[]): ReactNode {
  return (
    <>
      <div className="font-medium text-foreground">
        {row.name} <span className="num text-muted">{row.symbol}</span>
      </div>
      <div className="mt-0.5 text-muted">
        上榜 {row.appear}/{lists.length} · 共识度 {row.consensus} · 热度分 {row.score.toFixed(1)}
      </div>
      <div className="mt-1 space-y-0.5">
        {lists.map(list => {
          const rank = row.stock.ranks[list.key]
          return (
            <div key={list.key} className="flex items-center justify-between gap-3">
              <span>{list.name}</span>
              <span className="num">
                {rank == null
                  ? '未上榜'
                  : `第 ${rank} 名 · ${fmtPct(row.stock.change_pcts[list.key])}`}
              </span>
            </div>
          )
        })}
      </div>
      {row.concepts.length > 0 && (
        <div className="mt-1 text-muted">{row.concepts.slice(0, 5).join(' / ')}</div>
      )}
    </>
  )
}

function DetailRow({
  row,
  lists,
  colSpan,
}: {
  row: Row
  lists: HotListEntry[]
  colSpan: number
}) {
  const { change_pct_min: min, change_pct_max: max } = row.stock
  const hasSpread = min != null && max != null && Math.abs(max - min) > 1e-4
  return (
    <tr className="border-t border-border bg-elevated/30">
      <td colSpan={colSpan} className="px-4 py-3">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-secondary">
          <span className="font-medium text-foreground">{row.name}</span>
          <span className="num text-muted">{row.symbol}</span>
          <span>
            上榜 {row.appear}/{lists.length}
          </span>
          <span>最佳第 {row.best} 名</span>
          <span>均位 {row.avg?.toFixed(1) ?? '—'}</span>
          <span>名次标准差 {row.sd.toFixed(1)}</span>
          <span>共识度 {row.consensus}</span>
          <span>热度分 {row.score.toFixed(1)}</span>
          {hasSpread && (
            <span>
              多源涨幅区间 {fmtPct(min)} ~ {fmtPct(max)}
            </span>
          )}
        </div>
        <div className="mt-2 grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          {lists.map(list => {
            const rank = row.stock.ranks[list.key]
            const meta = row.stock.meta[list.key]
            if (rank == null) {
              return (
                <div
                  key={list.key}
                  className="rounded-card border border-border/60 px-2.5 py-2 text-[11px] text-muted"
                >
                  <div>{list.name}</div>
                  <div className="mt-0.5">未上榜</div>
                </div>
              )
            }
            const bits: string[] = []
            if (meta?.heat != null) bits.push(`热度 ${meta.heat}`)
            if (meta?.rank_chg) bits.push(`名次${meta.rank_chg > 0 ? '+' : ''}${meta.rank_chg}`)
            if (meta?.popularity) bits.push(meta.popularity)
            return (
              <div key={list.key} className="rounded-card border border-border bg-surface px-2.5 py-2">
                <div className="flex items-center justify-between text-[11px] text-muted">
                  <span>{list.name}</span>
                  <span>第 {rank} 名</span>
                </div>
                <div className="mt-1 flex items-baseline gap-2">
                  <span className="num text-base font-semibold">{rank}</span>
                  <span
                    className={cn('num text-xs', priceColorClass(row.stock.change_pcts[list.key]))}
                  >
                    {fmtPct(row.stock.change_pcts[list.key])}
                  </span>
                </div>
                {bits.length > 0 && <div className="mt-1 text-[11px] text-muted">{bits.join(' · ')}</div>}
              </div>
            )
          })}
        </div>
        {row.concepts.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-1">
            {row.concepts.map(concept => (
              <Tag key={concept}>{concept}</Tag>
            ))}
          </div>
        )}
      </td>
    </tr>
  )
}

export function HotListPage() {
  const { data, isLoading, isFetching, error, auto, toggleAuto, countdown, refresh } =
    useHotList('live')
  const tip = useTip()

  const [tab, setTab] = useState<TabId>('comp')
  const [filter, setFilter] = useState<FilterId>('all')
  const [q, setQ] = useState('')
  const [sortKey, setSortKey] = useState<SortKey>('score')
  const [sortDir, setSortDir] = useState<1 | -1>(-1)
  const [eachKey, setEachKey] = useState<string | null>(null)
  const [open, setOpen] = useState<Set<string>>(() => new Set())
  const [preview, setPreview] = useState<{ symbol: string; name: string } | null>(null)

  const lists = data?.lists ?? []
  const listCount = lists.length
  const stockMap = useMemo(
    () => new Map((data?.stocks ?? []).map(stock => [stock.symbol, stock])),
    [data],
  )

  const switchTab = (next: TabId) => {
    setTab(next)
    setFilter('all')
    setQ('')
    setSortKey(DEFAULT_SORT[next].key)
    setSortDir(DEFAULT_SORT[next].dir)
  }

  const toggleSort = (key: SortKey) => {
    if (sortKey === key) {
      setSortDir(dir => (dir === 1 ? -1 : 1))
    } else {
      setSortKey(key)
      setSortDir(ASC_BY_DEFAULT.has(key) ? 1 : -1)
    }
  }

  const toggleOpen = (symbol: string) => {
    setOpen(prev => {
      const next = new Set(prev)
      if (next.has(symbol)) next.delete(symbol)
      else next.add(symbol)
      return next
    })
  }

  const eachList = lists.find(list => list.key === eachKey) ?? lists[0] ?? null

  const rows = useMemo<Row[]>(() => {
    if (!data) return []
    let base: Row[]
    if (tab === 'each') {
      base = (eachList?.items ?? []).map(item => {
        const stock = stockMap.get(item.symbol)
        const row = stock
          ? toRow(stock)
          : {
              symbol: item.symbol,
              name: item.name,
              score: 0,
              raw: 0,
              appear: 0,
              best: null,
              avg: null,
              sd: 0,
              consensus: 0,
              pct: item.change_pct,
              concepts: item.concepts,
              limitUp: false,
              limitDown: false,
              stock: {
                symbol: item.symbol,
                name: item.name,
                ranks: {},
                change_pcts: {},
                meta: {},
                concepts: item.concepts,
                appear: 0,
                best: 0,
                avg: 0,
                sd: 0,
                consensus: 0,
                raw: 0,
                score: 0,
                change_pct: item.change_pct,
                change_pct_min: null,
                change_pct_max: null,
                limit_up: false,
                limit_down: false,
                price: item.price,
              } satisfies HotStockRow,
            }
        return { ...row, pct: item.change_pct, raw: item.rank }
      })
    } else if (tab === 'reson') {
      base = data.stocks
        .filter(stock => stock.appear >= Math.max(2, listCount - 1))
        .map(toRow)
    } else if (tab === 'diverge') {
      base = data.stocks.filter(stock => stock.appear >= 2).map(toRow)
    } else {
      base = data.stocks.map(toRow)
    }
    const keyword = q.trim()
    return base
      .filter(row => matches(row, filter, keyword, listCount))
      .sort((a, b) => compareValues(sortValue(a, sortKey), sortValue(b, sortKey), sortDir))
  }, [data, tab, eachList, stockMap, listCount, q, filter, sortKey, sortDir])

  const plateRows = useMemo(() => {
    const keyword = q.trim().toLowerCase()
    const filtered = (data?.plates ?? []).filter(
      plate => !keyword || plate.name.toLowerCase().includes(keyword),
    )
    return filtered.sort((a, b) =>
      compareValues(plateValue(a, sortKey), plateValue(b, sortKey), sortDir),
    )
  }, [data, q, sortKey, sortDir])

  const plateMaxAbs = useMemo(
    () => Math.max(0.0001, ...(data?.plates ?? []).map(p => Math.abs(p.change_pct ?? 0))),
    [data],
  )
  const plateGainRank = useMemo(() => {
    const sorted = [...(data?.plates ?? [])].sort(
      (a, b) => (b.change_pct ?? 0) - (a.change_pct ?? 0),
    )
    return new Map(sorted.map((plate, index) => [plate.code, index + 1]))
  }, [data])

  const th = (
    key: SortKey,
    label: string,
    opts: { align?: 'left' | 'right'; tip?: string; hideSm?: boolean } = {},
  ) => (
    <th
      key={key}
      onClick={() => toggleSort(key)}
      onMouseEnter={e => opts.tip && tip.show(opts.tip, e)}
      onMouseMove={tip.move}
      onMouseLeave={tip.hide}
      className={cn(
        'cursor-pointer select-none whitespace-nowrap px-3 py-2 text-[11px] font-medium text-muted transition-colors hover:text-foreground',
        opts.align === 'right' ? 'text-right' : 'text-left',
        opts.hideSm && 'hidden lg:table-cell',
        sortKey === key && 'text-foreground',
      )}
    >
      <span className="inline-flex items-center gap-1">
        {label}
        <span className="text-[10px]">{sortKey === key ? (sortDir > 0 ? '▲' : '▼') : '↕'}</span>
      </span>
    </th>
  )

  const exportCsv = () => {
    const stamp = new Date().toISOString().slice(0, 10)
    if (tab === 'plate') {
      downloadCsv(
        `人气榜_概念板块_${stamp}.csv`,
        ['热榜名次', '板块代码', '板块', '板块涨幅', '热度标记', '涨停家数', '热度'],
        plateRows.map(p => [
          p.rank,
          p.code,
          p.name,
          fmtPct(p.change_pct),
          p.hot_tag,
          p.tag,
          p.heat ?? '',
        ]),
      )
      return
    }
    downloadCsv(
      `人气榜_${tab}_${stamp}.csv`,
      ['排名', '代码', '名称', '热度分', '上榜数', '最佳名次', '平均名次', '共识度', '涨跌幅', '概念'],
      rows.map((row, i) => [
        i + 1,
        row.symbol,
        row.name,
        row.score,
        row.appear,
        row.best ?? '',
        row.avg?.toFixed(1) ?? '',
        row.consensus,
        fmtPct(row.pct),
        row.concepts.join('/'),
      ]),
    )
  }

  const hint =
    tab === 'comp'
      ? `共 ${rows.length} 只`
      : tab === 'reson'
        ? `≥${Math.max(2, listCount - 1)} 榜共振 ${rows.length} 只`
        : tab === 'diverge'
          ? `≥2 榜 · 按分歧度排序 ${rows.length} 只`
          : tab === 'plate'
            ? `同花顺概念热度 ${plateRows.length} 个`
            : tab === 'each'
              ? `${eachList?.name ?? '单榜'} 全量名次`
              : ''

  const sources = [...new Set(lists.map(list => list.source))].join(' · ')

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        title="人气榜汇总"
        titleExtra={
          data?.stale ? (
            <span className="rounded bg-warning/10 px-1.5 py-0.5 text-[11px] text-warning">
              含沿用数据
            </span>
          ) : null
        }
        subtitle={
          data
            ? `${sources || '多源'} · 数据生成 ${data.generated_at}`
            : isLoading
              ? '加载中…'
              : undefined
        }
        right={
          <div className="flex items-center gap-2">
            <span className="num text-xs text-muted">{countdown}</span>
            <button
              type="button"
              onClick={toggleAuto}
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2 text-xs text-secondary transition-colors hover:text-foreground"
            >
              {auto ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
              {auto ? '自动刷新' : '已暂停'}
            </button>
            <button
              type="button"
              onClick={refresh}
              disabled={isFetching}
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2 text-xs text-secondary transition-colors hover:text-foreground disabled:opacity-60"
            >
              <RefreshCw className={cn('h-3.5 w-3.5', isFetching && 'animate-spin')} />
              {isFetching ? '刷新中' : '刷新'}
            </button>
            <button
              type="button"
              onClick={exportCsv}
              disabled={!data}
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2 text-xs text-secondary transition-colors hover:text-foreground disabled:opacity-60"
            >
              <Download className="h-3.5 w-3.5" />
              CSV
            </button>
            <Link
              to="/hotlist-test"
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2 text-xs text-secondary transition-colors hover:text-foreground"
            >
              <Wrench className="h-3.5 w-3.5" />
              测试台
            </Link>
          </div>
        }
      />

      <div className="flex-1 space-y-3 overflow-auto px-5 py-4">
        {error && (
          <div className="rounded-card border border-danger/40 bg-danger/5 px-3 py-2 text-xs text-danger">
            读取人气榜失败：{error.message}
          </div>
        )}

        {data && data.errors.length > 0 && (
          <div className="rounded-card border border-warning/40 bg-warning/5 px-3 py-2 text-xs">
            <div className="flex items-center gap-1.5 text-warning">
              <AlertTriangle className="h-3.5 w-3.5" />
              {data.stale
                ? '部分榜单本轮未能刷新，已沿用上一次成功数据'
                : '部分数据源不可用'}
            </div>
            <ul className="mt-1 space-y-0.5 text-secondary">
              {data.errors.map(item => (
                <li key={item.key}>
                  <span className="text-foreground">{item.name}</span>：{item.message}
                </li>
              ))}
            </ul>
          </div>
        )}

        {data && (
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 xl:grid-cols-7">
            <StatCard label="覆盖标的" value={data.stats.total} hint={`${data.stats.list_count} 个榜单合并去重`} />
            <StatCard label="涨停家数" value={data.stats.limit_up} hint="任一源 ≥ 9.8%" tone="up" />
            <StatCard label="跌停家数" value={data.stats.limit_down} hint="任一源 ≤ -9.8%" tone="down" />
            <StatCard
              label="上涨 / 下跌"
              value={`${data.stats.up} / ${data.stats.down}`}
              hint={`平盘 ${data.stats.flat} 只`}
            />
            <StatCard
              label="平均涨幅"
              value={fmtPct(data.stats.avg_change_pct)}
              hint="全池均值"
              tone={(data.stats.avg_change_pct ?? 0) > 0 ? 'up' : 'down'}
            />
            <StatCard
              label="全榜覆盖"
              value={data.stats.full_coverage}
              hint={`${data.stats.list_count} 个榜单全部上榜`}
            />
            <StatCard
              label="多榜共振"
              value={data.stats.resonance}
              hint={`≥ ${Math.max(2, data.stats.list_count - 1)} 个榜单`}
            />
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border">
          <div className="flex items-center gap-1">
            {TABS.map(item => (
              <button
                key={item.id}
                type="button"
                onClick={() => switchTab(item.id)}
                className={cn(
                  '-mb-px border-b-2 px-3 py-2 text-xs transition-colors',
                  tab === item.id
                    ? 'border-accent text-foreground'
                    : 'border-transparent text-muted hover:text-secondary',
                )}
              >
                {item.label}
              </button>
            ))}
          </div>
          <span className="pb-1 text-[11px] text-muted">{hint}</span>
        </div>

        {tab !== 'about' && (
          <div className="flex flex-wrap items-center gap-2">
            {tab !== 'plate' && (
              <div className="flex items-center gap-1">
                {FILTERS.map(item => (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => setFilter(item.id)}
                    className={cn(
                      'inline-flex h-7 items-center rounded-btn px-2 text-xs transition-colors',
                      filter === item.id
                        ? 'bg-accent/15 text-accent'
                        : 'bg-elevated text-secondary hover:text-foreground',
                    )}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            )}
            <div className="relative">
              <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
              <input
                value={q}
                onChange={e => setQ(e.target.value)}
                placeholder="搜索名称 / 代码 / 概念"
                className="h-7 w-52 rounded-input border border-border bg-surface pl-7 pr-2 text-xs outline-none focus:border-accent"
              />
            </div>
            {tab === 'each' && lists.length > 0 && (
              <div className="flex items-center gap-1">
                {lists.map(list => (
                  <button
                    key={list.key}
                    type="button"
                    onClick={() => {
                      setEachKey(list.key)
                      setSortKey('rank')
                      setSortDir(1)
                    }}
                    className={cn(
                      'inline-flex h-7 items-center rounded-btn px-2 text-xs transition-colors',
                      eachList?.key === list.key
                        ? 'bg-accent/15 text-accent'
                        : 'bg-elevated text-secondary hover:text-foreground',
                    )}
                  >
                    {list.name} ({list.items.length})
                  </button>
                ))}
              </div>
            )}
          </div>
        )}

        {isLoading && !data && (
          <div className="py-16 text-center text-xs text-muted">正在汇总各站人气榜…</div>
        )}

        {data && tab === 'about' && <AboutPanel lists={lists} stats={data.stats} />}

        {data && tab === 'plate' && (
          <div className="overflow-x-auto rounded-card border border-border bg-surface">
            {plateRows.length === 0 ? (
              <div className="px-4 py-10 text-center text-xs text-muted">没有符合条件的数据</div>
            ) : (
              <table className="w-full text-xs">
                <thead className="bg-elevated/60">
                  <tr>
                    {th('rank', '热榜名次', { tip: TIPS.rank })}
                    {th('name', '概念板块', { tip: TIPS.name })}
                    {th('pct', '板块涨幅', { align: 'right', tip: TIPS.pct })}
                    {th('hot', '热度标记', { tip: TIPS.hot })}
                    {th('bar', '强度', { align: 'right', tip: TIPS.bar })}
                  </tr>
                </thead>
                <tbody>
                  {plateRows.map(plate => (
                    <tr key={plate.code} className="border-t border-border hover:bg-elevated/40">
                      <td className="px-3 py-2">
                        <RankBadge rank={plate.rank} />
                      </td>
                      <td className="px-3 py-2 font-medium text-foreground">{plate.name}</td>
                      <td
                        className={cn(
                          'num px-3 py-2 text-right',
                          priceColorClass(plate.change_pct),
                        )}
                      >
                        {fmtPct(plate.change_pct)}
                      </td>
                      <td className="px-3 py-2">
                        <div className="flex flex-wrap gap-1">
                          {plate.hot_tag && <Tag tone="hot">{plate.hot_tag}</Tag>}
                          {plate.tag && <Tag>{plate.tag}</Tag>}
                          {!plate.hot_tag && !plate.tag && <span className="text-muted">—</span>}
                        </div>
                      </td>
                      <td className="px-3 py-2 text-right">
                        <div className="inline-flex items-center gap-2">
                          <ScoreBar value={(Math.abs(plate.change_pct ?? 0) / plateMaxAbs) * 100} />
                          <span className="text-[11px] text-muted">
                            涨幅第 {plateGainRank.get(plate.code) ?? '—'}
                          </span>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}

        {data && tab !== 'plate' && tab !== 'about' && (
          <div className="overflow-x-auto rounded-card border border-border bg-surface">
            {rows.length === 0 ? (
              <EmptyState icon={Flame} title="没有符合条件的数据" hint="换个筛选条件或清空搜索词再试。" />
            ) : (
              <table className="w-full text-xs">
                <thead className="bg-elevated/60">
                  <tr>
                    {th('rank', '#', { tip: TIPS.rank })}
                    {th('name', '代码 / 名称', { tip: TIPS.name })}
                    {th('score', '热度分', { align: 'right', tip: TIPS.score })}
                    {th('appear', '上榜数', { align: 'right', tip: TIPS.appear })}
                    {th('best', '最佳', { align: 'right', tip: TIPS.best })}
                    {th('avg', '均位', { align: 'right', tip: TIPS.avg })}
                    {tab === 'diverge' && th('sd', '分歧', { align: 'right', tip: TIPS.sd })}
                    {th('consensus', '共识度', { align: 'right', tip: TIPS.consensus })}
                    {th('pct', '涨跌幅', { align: 'right', tip: TIPS.pct })}
                    {th('concepts', '概念', { tip: TIPS.concepts, hideSm: true })}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row, index) => (
                    <FragmentRow
                      key={row.symbol}
                      row={row}
                      index={index}
                      lists={lists}
                      listCount={listCount}
                      showSd={tab === 'diverge'}
                      open={open.has(row.symbol)}
                      onToggle={() => toggleOpen(row.symbol)}
                      onPreview={() => setPreview({ symbol: row.symbol, name: row.name })}
                      tip={tip}
                    />
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}
      </div>

      <TipLayer tip={tip.tip} />
      <StockPreviewDialog
        symbol={preview?.symbol ?? null}
        name={preview?.name}
        onClose={() => setPreview(null)}
      />
    </div>
  )
}

function FragmentRow({
  row,
  index,
  lists,
  listCount,
  showSd,
  open,
  onToggle,
  onPreview,
  tip,
}: {
  row: Row
  index: number
  lists: HotListEntry[]
  listCount: number
  showSd: boolean
  open: boolean
  onToggle: () => void
  onPreview: () => void
  tip: ReturnType<typeof useTip>
}) {
  const colSpan = showSd ? 10 : 9
  return (
    <>
      <tr className="border-t border-border hover:bg-elevated/40">
        <td className="px-3 py-2">
          <RankBadge rank={index + 1} />
        </td>
        <td className="px-3 py-2">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onPreview}
              title="打开个股详情"
              className="num hidden text-[11px] text-muted transition-colors hover:text-accent lg:inline"
            >
              {row.symbol}
            </button>
            <button
              type="button"
              onClick={onToggle}
              onMouseEnter={e => tip.show(stockTip(row, lists), e)}
              onMouseMove={tip.move}
              onMouseLeave={tip.hide}
              className="text-left font-medium text-foreground transition-colors hover:text-accent"
            >
              {row.name || row.symbol}
            </button>
            {row.limitUp && <Tag tone="up">涨停</Tag>}
            {row.limitDown && <Tag tone="down">跌停</Tag>}
          </div>
        </td>
        <td className="px-3 py-2 text-right">
          <div className="inline-flex items-center gap-2">
            <ScoreBar value={row.score} />
            <span className="num">{row.score.toFixed(1)}</span>
          </div>
        </td>
        <td className="px-3 py-2 text-right">
          <Dots count={row.appear} total={listCount} />
          <span className="num ml-1.5">{row.appear}</span>
        </td>
        <td className="num px-3 py-2 text-right">{row.best ?? '—'}</td>
        <td className="num px-3 py-2 text-right">{row.avg?.toFixed(1) ?? '—'}</td>
        {showSd && <td className="num px-3 py-2 text-right">{row.sd.toFixed(1)}</td>}
        <td className="num px-3 py-2 text-right">{row.consensus}</td>
        <td className={cn('num px-3 py-2 text-right', priceColorClass(row.pct))}>
          {fmtPct(row.pct)}
        </td>
        <td className="hidden px-3 py-2 text-[11px] text-secondary lg:table-cell">
          {row.concepts.length ? row.concepts.slice(0, 3).join(' · ') : '—'}
        </td>
      </tr>
      {open && <DetailRow row={row} lists={lists} colSpan={colSpan} />}
    </>
  )
}

function AboutPanel({
  lists,
  stats,
}: {
  lists: HotListEntry[]
  stats: { list_count: number; total: number }
}) {
  return (
    <div className="max-w-3xl space-y-4 rounded-card border border-border bg-surface px-4 py-4 text-xs leading-relaxed text-secondary">
      <section>
        <h3 className="text-sm font-medium text-foreground">数据来源</h3>
        <ul className="mt-1.5 list-inside list-disc space-y-0.5">
          {lists.map(list => (
            <li key={list.key}>
              {list.name}（{list.source}，{list.items.length} 只，权重 {Math.round(list.weight * 100)}%）
            </li>
          ))}
        </ul>
        <p className="mt-1.5">
          榜单由后端直接抓源站接口，代码、名称、涨幅都来自各站自己的数据；东财人气榜接口只给代码与名次，
          名称/涨跌幅用项目免费行情源补全。雪球热股榜需要登录态，未配置时该榜不可用并在上方明确提示，
          不会静默用空榜顶替。当前可用 {stats.list_count} 个榜单，合并去重 {stats.total} 只。
        </p>
      </section>

      <section>
        <h3 className="text-sm font-medium text-foreground">指标口径</h3>
        <p className="mt-1.5">
          <b className="text-foreground">上榜数</b>：在当前可用榜单里出现在几个，点阵图直观看覆盖广度。
          <br />
          <b className="text-foreground">热度分</b>：按各榜权重与名次位置加权求和后归一化到 0–100。
          <br />
          <b className="text-foreground">共识度</b>：由各榜名次标准差反推，100 表示各站位次几乎一致，数值低说明平台分歧大。
          <br />
          <b className="text-foreground">涨跌幅</b>：取各源中位数，展开详情可看多源区间。
          <br />
          <b className="text-foreground">涨停 / 跌停</b>：任一源涨幅 ≥9.8%（≤-9.8%）即标记，避免中位数把涨跌停抹平。
        </p>
      </section>

      <section>
        <h3 className="text-sm font-medium text-foreground">刷新机制</h3>
        <p className="mt-1.5">
          后端对快照做 5 分钟缓存，页面每 5 分钟强制要一次最新数据，右上角可暂停或手动刷新。
          单个榜单抓取失败时沿用它上一次成功的数据并在页面顶部标注；全部失败且没有可沿用数据时返回 503，
          不会显示空榜。
        </p>
      </section>

      <section>
        <h3 className="text-sm font-medium text-foreground">几个可以直接用的看法</h3>
        <ul className="mt-1.5 list-inside list-disc space-y-0.5">
          <li>
            <b className="text-foreground">多榜共振</b>：上榜数接近满格且共识度高 —— 多个平台同时关注，不是单一站点的情绪。
          </li>
          <li>
            <b className="text-foreground">榜单分歧</b>：名次标准差大但上榜不少 —— 有人猛推、有人不认，博弈空间大也最容易伤人。
          </li>
          <li>
            <b className="text-foreground">冷榜高涨幅</b>：涨幅靠前但只上 1 个榜，属于刚启动、情绪尚未扩散。
          </li>
          <li>
            <b className="text-foreground">概念板块</b>：个股热度前列若密集落在同一概念，那个方向当天就是主线。
          </li>
        </ul>
      </section>
    </div>
  )
}
