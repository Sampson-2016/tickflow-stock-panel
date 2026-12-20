/**
 * 人气榜人工测试台 (隐藏路由 /hotlist-test, 不进导航)。
 *
 * 覆盖难以手工复现的路径:
 *   - mock 模式: 固定夹具, 不触网、不受交易时段限制, 与真实快照物理隔离落盘;
 *   - 失败注入: 指定榜单"失败 1 次 / 连续失败 3 次", 验证降级与沿用;
 *   - TTL 覆盖: 把缓存调短, 快速验证过期重抓;
 *   - 循环查询: 连续强制抓取, 观察源站稳定性与限流表现;
 *   - 一键清除: 清当前模式或全部缓存与落盘。
 */
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowLeft,
  Database,
  RefreshCw,
  Repeat,
  Trash2,
  Zap,
} from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { toast } from '@/components/Toast'
import { cn } from '@/lib/cn'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useHotList, type HotListMode } from './useHotList'

/** 与后端 LIST_SPECS 对应; 注入失败时按 key 生效。 */
const SOURCES: { key: string; label: string }[] = [
  { key: 'ths_h24', label: '同花顺人气·24小时' },
  { key: 'ths_h1', label: '同花顺人气·1小时' },
  { key: 'em', label: '东方财富人气榜' },
  { key: 'xq', label: '雪球热股榜' },
  { key: 'plates', label: '同花顺概念板块榜' },
]

const TTL_PRESETS = [5, 60, 300]

interface RunLog {
  at: string
  ms: number
  listCount: number
  total: number
  errors: string[]
  stale: boolean
  message?: string
}

export function HotListTestPage() {
  const queryClient = useQueryClient()
  const [mode, setMode] = useState<HotListMode>('mock')
  const [source, setSource] = useState('em')
  const [runs, setRuns] = useState<RunLog[]>([])
  const [looping, setLooping] = useState(false)
  const [showRaw, setShowRaw] = useState(false)

  const { data, isFetching, error, refresh } = useHotList(mode)
  const status = useQuery({
    queryKey: QK.hotListStatus,
    queryFn: api.hotListStatus,
    refetchInterval: 5000,
  })

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: QK.hotListStatus })
    queryClient.invalidateQueries({ queryKey: QK.hotListSnapshot(mode) })
  }

  const inject = useMutation({
    mutationFn: (times: number) => api.hotListInject(source, times),
    onSuccess: () => {
      toast('已更新失败注入', 'success')
      invalidate()
    },
  })

  const ttl = useMutation({
    mutationFn: (seconds: number) => api.hotListTtl(seconds),
    onSuccess: res => {
      toast(`缓存 TTL 已设为 ${res.ttl_seconds}s`, 'success')
      invalidate()
    },
  })

  const clear = useMutation({
    mutationFn: (target: HotListMode | null) => api.hotListClear(target),
    onSuccess: res => {
      toast(`已清除: ${res.cleared.join(' / ')}`, 'success')
      invalidate()
    },
  })

  const runLoop = async (count: number) => {
    setLooping(true)
    const logs: RunLog[] = []
    for (let i = 0; i < count; i++) {
      const started = Date.now()
      const at = new Date().toLocaleTimeString('zh-CN', { hour12: false })
      try {
        const snap = await api.hotListSnapshot(mode, true)
        queryClient.setQueryData(QK.hotListSnapshot(mode), snap)
        logs.push({
          at,
          ms: Date.now() - started,
          listCount: snap.stats.list_count,
          total: snap.stats.total,
          errors: snap.errors.map(item => item.key),
          stale: snap.stale,
        })
      } catch (err) {
        logs.push({
          at,
          ms: Date.now() - started,
          listCount: 0,
          total: 0,
          errors: ['请求失败'],
          stale: false,
          message: (err as Error).message,
        })
      }
      if (i < count - 1) await new Promise(resolve => setTimeout(resolve, 2000))
    }
    setRuns(prev => [...logs.reverse(), ...prev].slice(0, 20))
    setLooping(false)
    invalidate()
  }

  const injected = status.data?.injected ?? {}

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        title="人气榜 · 人工测试台"
        subtitle="mock / 真实双通道 · 失败注入 · TTL 覆盖 · 循环查询"
        right={
          <Link
            to="/hotlist"
            className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2 text-xs text-secondary transition-colors hover:text-foreground"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            返回榜单
          </Link>
        }
      />

      <div className="flex-1 space-y-3 overflow-auto px-5 py-4 text-xs">
        {/* 模式 */}
        <section className="rounded-card border border-border bg-surface px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-muted">数据通道</span>
            {(['mock', 'live'] as const).map(item => (
              <button
                key={item}
                type="button"
                onClick={() => setMode(item)}
                className={cn(
                  'inline-flex h-7 items-center gap-1 rounded-btn px-2.5 transition-colors',
                  mode === item
                    ? 'bg-accent/15 text-accent'
                    : 'bg-elevated text-secondary hover:text-foreground',
                )}
              >
                <Database className="h-3.5 w-3.5" />
                {item === 'mock' ? 'mock(固定夹具)' : 'live(真实源站)'}
              </button>
            ))}
            <span className="text-[11px] text-muted">
              mock 不触网、不受交易时段限制；两者快照分别落在 hotlist/mock 与 hotlist/live 目录。
            </span>
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={refresh}
              disabled={isFetching}
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2.5 text-secondary transition-colors hover:text-foreground disabled:opacity-60"
            >
              <RefreshCw className={cn('h-3.5 w-3.5', isFetching && 'animate-spin')} />
              立即抓取(强制)
            </button>
            <button
              type="button"
              onClick={() => runLoop(3)}
              disabled={looping}
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2.5 text-secondary transition-colors hover:text-foreground disabled:opacity-60"
            >
              <Repeat className="h-3.5 w-3.5" />
              {looping ? '循环中…' : '循环查询 3 次(间隔 2s)'}
            </button>
            <button
              type="button"
              onClick={() => clear.mutate(mode)}
              disabled={clear.isPending}
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2.5 text-secondary transition-colors hover:text-foreground disabled:opacity-60"
            >
              <Trash2 className="h-3.5 w-3.5" />
              清除当前模式
            </button>
            <button
              type="button"
              onClick={() => clear.mutate(null)}
              disabled={clear.isPending}
              className="inline-flex h-7 items-center gap-1 rounded-btn bg-elevated px-2.5 text-secondary transition-colors hover:text-foreground disabled:opacity-60"
            >
              <Trash2 className="h-3.5 w-3.5" />
              清除全部
            </button>
          </div>
        </section>

        {/* 失败注入 + TTL */}
        <section className="grid gap-3 lg:grid-cols-2">
          <div className="rounded-card border border-border bg-surface px-4 py-3">
            <div className="text-muted">强制失败注入</div>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <select
                value={source}
                onChange={e => setSource(e.target.value)}
                className="h-7 rounded-input border border-border bg-surface px-2 text-xs outline-none focus:border-accent"
              >
                {SOURCES.map(item => (
                  <option key={item.key} value={item.key}>
                    {item.label}
                  </option>
                ))}
              </select>
              <button
                type="button"
                onClick={() => inject.mutate(1)}
                disabled={inject.isPending}
                className="inline-flex h-7 items-center gap-1 rounded-btn bg-warning/10 px-2.5 text-warning transition-colors hover:bg-warning/20"
              >
                <Zap className="h-3.5 w-3.5" />
                失败 1 次
              </button>
              <button
                type="button"
                onClick={() => inject.mutate(3)}
                disabled={inject.isPending}
                className="inline-flex h-7 items-center gap-1 rounded-btn bg-warning/10 px-2.5 text-warning transition-colors hover:bg-warning/20"
              >
                <Zap className="h-3.5 w-3.5" />
                连续失败 3 次
              </button>
              <button
                type="button"
                onClick={() => inject.mutate(0)}
                disabled={inject.isPending}
                className="inline-flex h-7 items-center rounded-btn bg-elevated px-2.5 text-secondary transition-colors hover:text-foreground"
              >
                清除注入
              </button>
            </div>
            <div className="mt-2 text-[11px] text-muted">
              当前注入：
              {Object.keys(injected).length === 0
                ? '无'
                : Object.entries(injected)
                    .map(([key, times]) => `${key} × ${times}`)
                    .join('，')}
            </div>
          </div>

          <div className="rounded-card border border-border bg-surface px-4 py-3">
            <div className="text-muted">缓存 TTL</div>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              {TTL_PRESETS.map(seconds => (
                <button
                  key={seconds}
                  type="button"
                  onClick={() => ttl.mutate(seconds)}
                  disabled={ttl.isPending}
                  className={cn(
                    'inline-flex h-7 items-center rounded-btn px-2.5 transition-colors',
                    status.data?.ttl_seconds === seconds
                      ? 'bg-accent/15 text-accent'
                      : 'bg-elevated text-secondary hover:text-foreground',
                  )}
                >
                  {seconds}s
                </button>
              ))}
              <span className="num text-[11px] text-muted">
                当前 {status.data?.ttl_seconds ?? '—'}s
              </span>
            </div>
            <div className="mt-2 text-[11px] text-muted">
              调短后可用"循环查询"快速验证缓存过期与重抓；页面自身仍是 5 分钟轮询。
            </div>
          </div>
        </section>

        {/* 服务端状态 */}
        <section className="rounded-card border border-border bg-surface px-4 py-3">
          <div className="text-muted">服务端状态</div>
          <div className="mt-2 grid gap-2 sm:grid-cols-2">
            {(['live', 'mock'] as const).map(item => {
              const info = status.data?.[item]
              return (
                <div key={item} className="rounded-card border border-border/60 px-3 py-2">
                  <div className="flex items-center justify-between">
                    <span className="font-medium text-foreground">{item}</span>
                    <span className="text-[11px] text-muted">
                      {info?.cached ? '缓存有效' : '无缓存'}
                      {info?.stale ? ' · 含沿用数据' : ''}
                    </span>
                  </div>
                  <div className="num mt-1 text-[11px] text-muted">
                    生成于 {info?.generated_at ?? '—'}
                  </div>
                </div>
              )
            })}
          </div>
        </section>

        {error && (
          <div className="rounded-card border border-danger/40 bg-danger/5 px-3 py-2 text-danger">
            请求失败：{error.message}
          </div>
        )}

        {/* 快照摘要 */}
        <section className="rounded-card border border-border bg-surface px-4 py-3">
          <div className="flex items-center justify-between">
            <span className="text-muted">当前快照（{mode}）</span>
            <button
              type="button"
              onClick={() => setShowRaw(v => !v)}
              className="text-[11px] text-secondary hover:text-foreground"
            >
              {showRaw ? '收起原始 JSON' : '展开原始 JSON'}
            </button>
          </div>
          {data ? (
            <>
              <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-secondary">
                <span>生成 {data.generated_at}</span>
                <span>榜单 {data.stats.list_count}</span>
                <span>标的 {data.stats.total}</span>
                <span>涨停 {data.stats.limit_up}</span>
                <span>跌停 {data.stats.limit_down}</span>
                <span>共振 {data.stats.resonance}</span>
                <span>{data.cached ? '命中缓存' : '本次抓取'}</span>
                {data.stale && <span className="text-warning">含沿用数据</span>}
              </div>
              <table className="mt-2 w-full">
                <thead className="text-[11px] text-muted">
                  <tr>
                    <th className="px-2 py-1 text-left">榜单</th>
                    <th className="px-2 py-1 text-right">条数</th>
                    <th className="px-2 py-1 text-left">抓取时间</th>
                    <th className="px-2 py-1 text-left">状态</th>
                  </tr>
                </thead>
                <tbody>
                  {data.lists.map(list => (
                    <tr key={list.key} className="border-t border-border">
                      <td className="px-2 py-1.5 text-foreground">{list.name}</td>
                      <td className="num px-2 py-1.5 text-right">{list.items.length}</td>
                      <td className="num px-2 py-1.5 text-muted">{list.fetched_at}</td>
                      <td className="px-2 py-1.5">
                        {list.reused ? (
                          <span className="text-warning">沿用上次数据</span>
                        ) : (
                          <span className="text-muted">本次抓取</span>
                        )}
                      </td>
                    </tr>
                  ))}
                  <tr className="border-t border-border">
                    <td className="px-2 py-1.5 text-foreground">同花顺概念板块榜</td>
                    <td className="num px-2 py-1.5 text-right">{data.plates.length}</td>
                    <td className="num px-2 py-1.5 text-muted">—</td>
                    <td className="px-2 py-1.5">
                      {data.plates_reused ? (
                        <span className="text-warning">沿用上次数据</span>
                      ) : (
                        <span className="text-muted">本次抓取</span>
                      )}
                    </td>
                  </tr>
                </tbody>
              </table>
              {data.errors.length > 0 && (
                <ul className="mt-2 space-y-1 text-[11px]">
                  {data.errors.map(item => (
                    <li key={item.key} className="flex items-start gap-1.5 text-warning">
                      <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
                      <span>
                        <b className="font-medium">{item.name}</b>：{item.message}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
              {showRaw && (
                <pre className="mt-2 max-h-96 overflow-auto rounded-card border border-border bg-base p-2 text-[11px] leading-relaxed text-secondary">
                  {JSON.stringify(data, null, 2)}
                </pre>
              )}
            </>
          ) : (
            <div className="py-6 text-center text-muted">暂无快照</div>
          )}
        </section>

        {/* 循环查询记录 */}
        {runs.length > 0 && (
          <section className="rounded-card border border-border bg-surface px-4 py-3">
            <div className="text-muted">循环查询记录</div>
            <table className="mt-2 w-full">
              <thead className="text-[11px] text-muted">
                <tr>
                  <th className="px-2 py-1 text-left">时间</th>
                  <th className="px-2 py-1 text-right">耗时</th>
                  <th className="px-2 py-1 text-right">榜单</th>
                  <th className="px-2 py-1 text-right">标的</th>
                  <th className="px-2 py-1 text-left">失败源</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((run, index) => (
                  <tr key={`${run.at}-${index}`} className="border-t border-border">
                    <td className="num px-2 py-1.5 text-muted">{run.at}</td>
                    <td className="num px-2 py-1.5 text-right">{run.ms}ms</td>
                    <td className="num px-2 py-1.5 text-right">{run.listCount}</td>
                    <td className="num px-2 py-1.5 text-right">{run.total}</td>
                    <td className="px-2 py-1.5">
                      {run.errors.length === 0 ? (
                        <span className="text-muted">无</span>
                      ) : (
                        <span className="text-warning">
                          {run.errors.join('、')}
                          {run.message ? `（${run.message}）` : ''}
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        )}
      </div>
    </div>
  )
}
