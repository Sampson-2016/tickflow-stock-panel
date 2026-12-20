import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Flame, RefreshCw, Search } from 'lucide-react'
import { api, type ZtPoolRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { fmtPrice, fmtVolume, fmtBigNum, priceColorClass } from '@/lib/format'
import { PageHeader } from '@/components/PageHeader'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'

/**
 * 涨停监控 — 东财专题股池盘中实时数据 (对标「A股涨停实时监控」形态)。
 *
 * 数据链路: 前端 10s (盘中) / 120s (收盘) 轮询 → GET /api/zt-pool →
 * 后端 ZtPoolService (TTL 缓存 5s) → 东财 push2ex 三池接口。
 * 与「连板梯队」互补: 连板梯队基于收盘后富集数据, 本页是盘中实时口径。
 * 口径与设计: docs/zt-pool-monitor.md
 */

type PoolKey = 'zt' | 'zb' | 'dt'

const POOL_TABS: { key: PoolKey; label: string }[] = [
  { key: 'zt', label: '涨停池' },
  { key: 'zb', label: '炸板池' },
  { key: 'dt', label: '跌停池' },
]

/** 后端 change_pct 为百分数制 (9.97 = 9.97%), 与 fmtPct (小数制) 不同 */
function fmtPctRaw(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(2)}%`
}

function fmtAsOf(s: string | null | undefined): string {
  if (!s || s.length !== 8) return s ?? '—'
  return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`
}

// 一字板口径: 首次/最后封板时间均为 09:25:00 (集合竞价封死)
const YIZI_TIME = '09:25:00'

function isYizi(r: ZtPoolRow): boolean {
  return r.first_seal_time === YIZI_TIME && r.last_seal_time === YIZI_TIME
}

type SortKey = keyof Pick<
  ZtPoolRow,
  'change_pct' | 'price' | 'amount' | 'float_mv' | 'turnover' | 'seal_amount'
  | 'first_seal_time' | 'last_seal_time' | 'reopen_count' | 'boards'
>

interface SortState { key: SortKey; dir: 'asc' | 'desc' }

// 涨跌幅列在跌停池为负值, 统一用绝对语义排序即可
function cmp(a: ZtPoolRow, b: ZtPoolRow, key: SortKey): number {
  const va = a[key] as number | string | null
  const vb = b[key] as number | string | null
  if (va == null && vb == null) return 0
  if (va == null) return -1
  if (vb == null) return 1
  if (typeof va === 'string' || typeof vb === 'string') {
    return String(va).localeCompare(String(vb))
  }
  return (va as number) - (vb as number)
}

export function ZtMonitor() {
  const [pool, setPool] = useState<PoolKey>('zt')
  const [query, setQuery] = useState('')
  const [lianbanOnly, setLianbanOnly] = useState(false)
  const [yiziOnly, setYiziOnly] = useState(false)
  const [sort, setSort] = useState<SortState>({ key: 'last_seal_time', dir: 'desc' })
  const [preview, setPreview] = useState<{ symbol: string; name: string } | null>(null)

  const result = useQuery({
    queryKey: QK.ztPool(),
    queryFn: () => api.ztPool(),
    // 盘中 10s 轮询; 收盘/休市 120s (拿到的是最近交易日快照, 低频确认即可)
    refetchInterval: result => (result.state.data?.is_trading_time ? 10_000 : 120_000),
  })

  const data = result.data
  const summary = data?.summary

  // 当前池明细 + 前端筛选 (连板/一字板筛选仅对涨停池有意义)
  const rows = useMemo(() => {
    let list: ZtPoolRow[] = data?.pools?.[pool] ?? []
    if (pool === 'zt') {
      if (lianbanOnly) list = list.filter(r => (r.boards ?? 0) >= 2)
      if (yiziOnly) list = list.filter(isYizi)
    }
    const q = query.trim().toLowerCase()
    if (q) {
      list = list.filter(r =>
        `${r.code} ${r.symbol} ${r.name ?? ''} ${r.industry ?? ''}`.toLowerCase().includes(q),
      )
    }
    return [...list].sort((a, b) => (sort.dir === 'asc' ? 1 : -1) * cmp(a, b, sort.key))
  }, [data, pool, lianbanOnly, yiziOnly, query, sort])

  const toggleSort = (key: SortKey) => {
    setSort(prev => (
      prev.key === key
        ? { key, dir: prev.dir === 'asc' ? 'desc' : 'asc' }
        : { key, dir: 'desc' }
    ))
  }

  const total = data?.pools?.[pool]?.length ?? 0

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0">
        <PageHeader
          title="涨停监控"
          subtitle="东财专题股池 · 盘中实时"
          right={
            <div className="flex items-center gap-2">
              {data && (
                <span className="text-[10px] text-muted">
                  {fmtAsOf(data.as_of)}
                  <span className="mx-1.5">·</span>
                  {data.is_trading_time ? (
                    <span className="text-bull">盘中 · 10s 轮询</span>
                  ) : (
                    <span>已收盘 · 展示收盘快照</span>
                  )}
                  <span className="mx-1.5">·</span>
                  取数 {data.fetched_at}
                </span>
              )}
              {data?.degraded && (
                <span
                  className="inline-flex h-7 items-center rounded border border-warning/40 bg-warning/10 px-2 text-[10px] font-medium text-warning"
                  title={`部分数据源拉取失败: ${data.failed_pools.join(', ')} — 已降级为空池展示`}
                >
                  部分池降级
                </span>
              )}
              <button
                type="button"
                onClick={() => result.refetch()}
                className="inline-flex h-7 items-center gap-1 rounded border border-border bg-base px-2 text-[11px] text-secondary transition-colors hover:text-foreground"
                title="立即刷新"
              >
                <RefreshCw className={`h-3 w-3 ${result.isFetching ? 'animate-spin' : ''}`} />
                刷新
              </button>
            </div>
          }
        />
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-3 px-5 py-4">
        {/* 概览指标卡片 */}
        <div className="grid shrink-0 grid-cols-4 gap-2 md:grid-cols-8">
          <StatCard label="涨停" value={summary ? String(summary.zt_count) : '—'} tone="bull" />
          <StatCard label="跌停" value={summary ? String(summary.dt_count) : '—'} tone="bear" />
          <StatCard label="炸板" value={summary ? String(summary.zb_count) : '—'} tone="warning" />
          <StatCard
            label="封板率"
            value={summary?.seal_rate != null ? `${(summary.seal_rate * 100).toFixed(1)}%` : '—'}
            hint="涨停 / (涨停+炸板)"
          />
          <StatCard label="封单总额" value={summary ? fmtBigNum(summary.total_seal_amount) : '—'} />
          <StatCard label="最高连板" value={summary ? `${summary.max_boards} 板` : '—'} />
          <StatCard label="连板家数" value={summary ? String(summary.lianban_count) : '—'} />
          <StatCard label="一字板" value={summary ? String(summary.yizi_count) : '—'} />
        </div>

        {/* 工具行: 池子切换 + 筛选 + 搜索 */}
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <div className="flex rounded border border-border bg-base p-0.5">
            {POOL_TABS.map(t => (
              <button
                key={t.key}
                type="button"
                onClick={() => setPool(t.key)}
                className={`h-6 rounded px-2.5 text-[11px] font-medium transition-colors ${
                  pool === t.key
                    ? 'bg-elevated text-foreground'
                    : 'text-secondary hover:text-foreground'
                }`}
              >
                {t.label}
                {data?.pools && (
                  <span className="ml-1 text-[10px] text-muted">{data.pools[t.key].length}</span>
                )}
              </button>
            ))}
          </div>
          <label
            className="flex items-center gap-1.5 text-[11px] text-secondary"
            title="只看连板数 ≥ 2 的标的 (仅涨停池)"
          >
            <input
              type="checkbox"
              checked={lianbanOnly}
              disabled={pool !== 'zt'}
              onChange={e => setLianbanOnly(e.target.checked)}
              className="h-3 w-3 accent-accent"
            />
            仅看连板
          </label>
          <label
            className="flex items-center gap-1.5 text-[11px] text-secondary"
            title="只看一字板: 首末封板时间均为 09:25:00 (仅涨停池)"
          >
            <input
              type="checkbox"
              checked={yiziOnly}
              disabled={pool !== 'zt'}
              onChange={e => setYiziOnly(e.target.checked)}
              className="h-3 w-3 accent-accent"
            />
            仅看一字板
          </label>
          <span className="text-[10px] text-muted">共 {total} 只 · 筛选后 {rows.length} 只</span>
          <div className="relative ml-auto">
            <Search className="absolute left-2 top-1.5 h-3.5 w-3.5 text-muted" />
            <input
              value={query}
              onChange={e => setQuery(e.target.value)}
              placeholder="搜索代码/名称/行业"
              className="h-7 w-44 rounded border border-border bg-base pl-7 pr-2 text-[11px] text-foreground"
            />
          </div>
        </div>

        {/* 主表: 剩余空间内滚动 */}
        <div className="min-h-0 flex-1 overflow-auto rounded-card border border-border bg-surface">
          <table className="w-full min-w-[980px] text-xs">
            <thead className="sticky top-0 z-10 bg-surface">
              <tr className="border-b border-border text-[10px] uppercase tracking-wider text-muted">
                <th className="w-10 px-2 py-2 text-right">#</th>
                <th className="px-2 py-2 text-left">代码 / 名称</th>
                <SortTh label="涨跌幅" k="change_pct" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="最新价" k="price" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="成交额" k="amount" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="流通市值" k="float_mv" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="换手率" k="turnover" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="封板资金" k="seal_amount" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="首次封板" k="first_seal_time" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="最后封板" k="last_seal_time" sort={sort} onSort={toggleSort} align="right" />
                <SortTh label="炸板" k="reopen_count" sort={sort} onSort={toggleSort} align="center" />
                <SortTh label="连板" k="boards" sort={sort} onSort={toggleSort} align="center" />
                <th className="px-2 py-2 text-center">涨停统计</th>
                <th className="px-2 py-2 text-left">行业</th>
              </tr>
            </thead>
            <tbody>
              {result.isLoading ? (
                <tr>
                  <td colSpan={14} className="px-3 py-10 text-center text-muted">
                    正在拉取实时涨停池…
                  </td>
                </tr>
              ) : result.isError ? (
                <tr>
                  <td colSpan={14} className="px-3 py-10 text-center text-danger">
                    数据拉取失败: {(result.error as Error).message}
                  </td>
                </tr>
              ) : rows.length === 0 ? (
                <tr>
                  <td colSpan={14} className="px-3 py-10 text-center text-muted">
                    {data ? '当前筛选条件下没有标的' : '暂无数据'}
                  </td>
                </tr>
              ) : (
                rows.map((r, i) => (
                  <tr
                    key={r.symbol}
                    onClick={() => setPreview({ symbol: r.symbol, name: r.name || r.symbol })}
                    className="cursor-pointer border-b border-border/50 transition-colors hover:bg-elevated/50"
                  >
                    <td className="px-2 py-1.5 text-right tabular-nums text-muted">{i + 1}</td>
                    <td className="px-2 py-1.5">
                      <span className="font-mono text-[11px] text-secondary">{r.code}</span>
                      <span className="ml-2 font-medium text-foreground">{r.name}</span>
                      {isYizi(r) && (
                        <span className="ml-1.5 rounded bg-danger/10 px-1 py-px text-[9px] font-medium text-danger">一字</span>
                      )}
                    </td>
                    <td className={`px-2 py-1.5 text-right tabular-nums ${priceColorClass(r.change_pct)}`}>
                      {fmtPctRaw(r.change_pct)}
                    </td>
                    <td className="px-2 py-1.5 text-right tabular-nums">{fmtPrice(r.price)}</td>
                    <td className="px-2 py-1.5 text-right tabular-nums text-secondary">{fmtVolume(r.amount)}</td>
                    <td className="px-2 py-1.5 text-right tabular-nums text-secondary">{fmtBigNum(r.float_mv)}</td>
                    <td className="px-2 py-1.5 text-right tabular-nums text-secondary">
                      {r.turnover != null ? `${r.turnover.toFixed(2)}%` : '—'}
                    </td>
                    <td className="px-2 py-1.5 text-right tabular-nums text-warning">
                      {fmtVolume(r.seal_amount)}
                    </td>
                    <td className="px-2 py-1.5 text-right tabular-nums text-secondary">
                      {r.first_seal_time ?? '—'}
                    </td>
                    <td className="px-2 py-1.5 text-right tabular-nums text-secondary">
                      {r.last_seal_time ?? '—'}
                    </td>
                    <td className="px-2 py-1.5 text-center tabular-nums">
                      {(r.reopen_count ?? 0) > 0 ? (
                        <span className="text-warning">{r.reopen_count}</span>
                      ) : (
                        <span className="text-muted">0</span>
                      )}
                    </td>
                    <td className="px-2 py-1.5 text-center">
                      {(r.boards ?? 0) >= 2 ? (
                        <span className="inline-flex items-center gap-0.5 rounded bg-danger/10 px-1.5 py-px font-medium text-danger">
                          <Flame className="h-2.5 w-2.5" />
                          {r.boards}
                        </span>
                      ) : (
                        <span className="text-muted">{r.boards ?? '—'}</span>
                      )}
                    </td>
                    <td className="px-2 py-1.5 text-center text-[10px] tabular-nums text-muted">
                      {r.zt_days != null && r.zt_count != null ? `${r.zt_count}/${r.zt_days}天` : '—'}
                    </td>
                    <td className="px-2 py-1.5 text-secondary">{r.industry ?? '—'}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <p className="shrink-0 text-[10px] text-muted">
          数据来源: 东方财富专题股池 (盘中实时) · 封板率 = 涨停/(涨停+炸板) ·
          点击行查看个股详情 · 与「连板梯队」页口径互补 (该页为收盘后富集数据)
        </p>
      </div>

      {preview && (
        <StockPreviewDialog
          symbol={preview.symbol}
          name={preview.name}
          onClose={() => setPreview(null)}
        />
      )}
    </div>
  )
}

function StatCard({
  label, value, tone, hint,
}: {
  label: string
  value: string
  tone?: 'bull' | 'bear' | 'warning'
  hint?: string
}) {
  const toneCls = tone === 'bull' ? 'text-bull' : tone === 'bear' ? 'text-bear' : tone === 'warning' ? 'text-warning' : 'text-foreground'
  return (
    <div className="rounded-card border border-border bg-surface px-3 py-2" title={hint}>
      <div className="text-[10px] text-muted">{label}</div>
      <div className={`mt-0.5 text-lg font-semibold leading-tight tabular-nums ${toneCls}`}>{value}</div>
    </div>
  )
}

function SortTh({
  label, k, sort, onSort, align,
}: {
  label: string
  k: SortKey
  sort: SortState
  onSort: (k: SortKey) => void
  align: 'right' | 'center' | 'left'
}) {
  const active = sort.key === k
  return (
    <th className={`px-2 py-2 text-${align}`}>
      <button
        type="button"
        onClick={() => onSort(k)}
        className={`inline-flex items-center gap-0.5 hover:text-foreground ${active ? 'text-foreground' : ''}`}
        title="点击排序"
      >
        {label}
        {active && (
          <span className="text-[8px] leading-none">{sort.dir === 'asc' ? '▲' : '▼'}</span>
        )}
      </button>
    </th>
  )
}
