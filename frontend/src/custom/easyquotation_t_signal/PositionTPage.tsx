import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import {
  DndContext,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
  type DragEndEvent,
} from '@dnd-kit/core'
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import {
  AlertTriangle,
  Bell,
  BellRing,
  Calculator,
  ChevronDown,
  ChevronRight,
  GripHorizontal,
  GripVertical,
  LayoutGrid,
  Plus,
  Settings2,
  Trash2,
  X,
  XCircle,
} from 'lucide-react'
import { cn } from '@/lib/cn'
import {
  US_SESSION_TABS,
  marketOf,
  usSessionOfTs,
  type UsSessionKey,
} from '@/lib/tradingSessions'
import { EmptyState } from '@/components/EmptyState'
import { StockPanel } from '@/components/StockPanel'
import {
  useFreeRealtimeIntradayRefetchMs,
  useFreeRealtimeTestStatus,
  useMockSwitchHidden,
} from '@/custom/free_realtime/hooks'
import { AddPositionDialog } from './AddPositionDialog'
import { RiskSettings, riskField, IopvInput } from './RiskSettings'
import { CycleForm } from './CycleForm'
import { ReplayDialog } from './ReplayDialog'
import { CostHintDialog } from './CostHintDialog'
import { MultiStockGrid, type GridPreset } from './MultiStockGrid'
import { KospiStrip } from './KospiStrip'
import { buildTradeMarks, fetchRecentMarks, recentMarksKey } from './signalMarks'
import {
  tSignalApi,
  type SymbolOverride,
  type TSignalConfig,
  type TSignalDailyRegime,
  type TSignalItem,
  type TSignalStatItem,
} from './api'

const QK = ['t-signal'] as const

const statusKey = () => [...QK, 'status'] as const
const configKey = () => [...QK, 'config'] as const
const positionsKey = () => [...QK, 'positions'] as const
const signalsKey = (source: 'real' | 'mock') => [...QK, 'signals', 'recent', source] as const
const dailyRegimeKey = (symbol: string) => [...QK, 'daily-regime', symbol] as const

/** 读取 localStorage 里的 JSON 字符串数组（损坏/缺省返回 []） */
function parseJsonStringArray(raw: string | null): string[] {
  try {
    const v = JSON.parse(raw || '[]')
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []
  } catch {
    return []
  }
}

/** 解析整数并夹在 [lo, hi]，非法时回退 fallback */
function clampInt(raw: string | null, lo: number, hi: number, fallback: number): number {
  const n = parseInt(raw ?? '', 10)
  return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : fallback
}

/** 清洗多股同列组合数组（本地缓存与后端响应同口径）：丢弃非法项、最多 20 个 */
function normalizeGridPresets(raw: unknown): GridPreset[] {
  if (!Array.isArray(raw)) return []
  const out: GridPreset[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const rec = item as GridPreset
    const id = typeof rec.id === 'string' ? rec.id : ''
    const name = typeof rec.name === 'string' ? rec.name.trim().slice(0, 24) : ''
    if (!id || !name) continue
    const cols = clampInt(String(rec.cols ?? ''), 1, 5, 2)
    const rows = clampInt(String(rec.rows ?? ''), 1, 5, 2)
    out.push({
      id,
      name,
      cols,
      rows,
      pinned: Array.isArray(rec.pinned)
        ? rec.pinned.filter((x: unknown): x is string => typeof x === 'string')
        : [],
      order: Array.isArray(rec.order)
        ? rec.order.filter((x: unknown): x is string => typeof x === 'string')
        : [],
      updatedAt: typeof rec.updatedAt === 'number' ? rec.updatedAt : undefined,
    })
  }
  return out.slice(0, 20)
}

type PositionListData = Awaited<ReturnType<typeof tSignalApi.listPositions>>

function dailyRegimeTone(regime?: string) {
  if (regime === 'trend_up') {
    return {
      box: 'border-bull/30 bg-bull/5',
      label: 'text-bull',
      chip: 'border-bull/30 bg-bull/10 text-bull',
    }
  }
  if (regime === 'trend_down') {
    return {
      box: 'border-bear/30 bg-bear/5',
      label: 'text-bear',
      chip: 'border-bear/30 bg-bear/10 text-bear',
    }
  }
  if (regime === 'range') {
    return {
      box: 'border-accent/25 bg-accent/5',
      label: 'text-accent',
      chip: 'border-accent/30 bg-accent/10 text-accent',
    }
  }
  return {
    box: 'border-border bg-elevated/40',
    label: 'text-muted',
    chip: 'border-border bg-muted/40 text-muted',
  }
}

function DailyRegimeBanner({
  data,
  loading,
  error,
}: {
  data?: TSignalDailyRegime
  loading: boolean
  error: boolean
}) {
  if (loading && !data) {
    return (
      <div className="shrink-0 rounded-card border border-border bg-elevated/40 px-3 py-2 text-xs text-muted">
        日线定调加载中...
      </div>
    )
  }
  if (error || !data) {
    return (
      <div className="shrink-0 rounded-card border border-border bg-elevated/40 px-3 py-2 text-xs text-muted">
        日线定调暂不可用
      </div>
    )
  }
  const tone = dailyRegimeTone(data.regime)
  const spread = typeof data.spread_pct === 'number' ? data.spread_pct : null
  const momentum5 = typeof data.momentum5_pct === 'number' ? data.momentum5_pct : null
  const position60 = typeof data.position60_pct === 'number' ? data.position60_pct : null
  const vol20 = typeof data.vol20_pct === 'number' ? data.vol20_pct : null
  const trendThreshold =
    typeof data.trend_threshold_pct === 'number' ? data.trend_threshold_pct : null
  const strongThreshold =
    typeof data.strong_threshold_pct === 'number' ? data.strong_threshold_pct : null
  return (
    <div className={`shrink-0 rounded-card border px-3 py-2 text-xs ${tone.box}`}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className={`font-medium ${tone.label}`}>日线定调 · {data.label}</span>
        {data.strength === 'strong' && (
          <span className={`px-1.5 py-0.5 rounded border text-[10px] ${tone.chip}`}>强单边</span>
        )}
        {spread !== null && (
          <span className="font-mono text-[10px] text-muted">
            MA5-MA20 {spread > 0 ? '+' : ''}{spread.toFixed(2)}%
          </span>
        )}
        {trendThreshold !== null && (
          <span
            className="font-mono text-[10px] text-muted"
            title={`近20日波动率 ${vol20 !== null ? vol20.toFixed(2) : '-'}%；强单边阈值 ±${strongThreshold !== null ? strongThreshold.toFixed(2) : '-'}%`}
          >
            阈值 ±{trendThreshold.toFixed(2)}%
          </span>
        )}
        {momentum5 !== null && (
          <span className="font-mono text-[10px] text-muted">
            5日 {momentum5 > 0 ? '+' : ''}{momentum5.toFixed(2)}%
          </span>
        )}
        {position60 !== null && (
          <span className="font-mono text-[10px] text-muted">
            60日位置 {position60.toFixed(0)}%
          </span>
        )}
        {data.last_date && (
          <span className="text-[10px] text-muted">截至 {data.last_date}</span>
        )}
      </div>
      <div className="mt-0.5 leading-relaxed text-secondary">{data.action}</div>
    </div>
  )
}

interface ConfigDraft {
  trade_mode: TSignalConfig['trade_mode']
  risk: TSignalConfig['risk']
  managed_vwap: boolean
  price_change_pct_threshold: string
  volume_ratio_threshold: string
  big_order_imbalance_threshold: string
  cooldown_seconds: string
  signal_score_threshold: string
  min_symbol_interval_sec: string
  max_daily_signals_per_symbol: string
  auto_push_to_feishu: boolean
  strategies: string[]
}
const toDraft = (c: TSignalConfig): ConfigDraft => ({
  trade_mode: c.trade_mode, risk: c.risk,
  managed_vwap: c.managed_vwap,
  price_change_pct_threshold: String(c.price_change_pct_threshold),
  volume_ratio_threshold: String(c.volume_ratio_threshold),
  big_order_imbalance_threshold: String(Math.round(c.big_order_imbalance_threshold * 100)),
  cooldown_seconds: String(c.cooldown_seconds),
  signal_score_threshold: String(c.signal_score_threshold ?? 60),
  min_symbol_interval_sec: String(c.min_symbol_interval_sec ?? 300),
  max_daily_signals_per_symbol: String(c.max_daily_signals_per_symbol ?? -1),
  auto_push_to_feishu: c.auto_push_to_feishu === true,
  strategies: [...(c.strategies ?? [])],
})

function formatSignalPrice(price: number): string {
  if (!Number.isFinite(price) || price <= 0) return '-'
  return price >= 10 ? price.toFixed(2) : price.toFixed(3)
}

function signalSideMeta(side?: string) {
  const buy = side === 'buy'
  const sell = side === 'sell'
  return {
    buy,
    sell,
    label: buy ? '买入' : sell ? '卖出' : '中性',
    mark: buy ? 'B' : sell ? 'S' : '·',
    row: buy
      ? 'border-l-bull bg-bull/5 hover:bg-bull/10'
      : sell
        ? 'border-l-bear bg-bear/5 hover:bg-bear/10'
        : 'border-l-border hover:bg-accent/5',
    chip: buy
      ? 'border-bull/30 bg-bull/10 text-bull'
      : sell
        ? 'border-bear/30 bg-bear/10 text-bear'
        : 'border-border bg-muted/40 text-muted',
  }
}

// 策略选项：key 与后端 STRATEGY_KINDS 对应
const STRATEGY_OPTIONS: Array<{ key: string; label: string; desc: string }> = [
  { key: 'price_change', label: '涨跌幅阈值', desc: '现价相对昨收波动超阈值' },
  { key: 'volume_surge', label: '量比异动', desc: '即时成交额相对近期窗口放量' },
  { key: 'big_order_imbalance', label: '买卖盘失衡', desc: '买一/卖一挂单量失衡' },
  { key: 'vwap_z', label: 'VWAP标准化回归', desc: '震荡市偏离达分市场阈值后收回，结合量比确认' },
  { key: 'vwap_pullback', label: 'VWAP顺势回踩', desc: '趋势回踩 EMA8 或局部均价，等待恢复方向' },
  { key: 'vwap_revert', label: 'VWAP均价回归', desc: '现价偏离当日均价过大，回归倾向做T' },
  { key: 'rsi_extreme', label: 'RSI极值反转', desc: '短周期RSI超买/超卖反转倾向' },
  { key: 'range_break', label: '分时区间突破', desc: '突破/跌破近期分时区间沿，顺势做T' },
  { key: 'grid', label: '日内网格', desc: '以当日均价为中枢，缺失时用昨收，每偏离一档高抛/低吸' },
  { key: 'boll_revert', label: '布林带回归', desc: '触及1分钟布林外轨，短线均值回归' },
  { key: 'opening_range_break', label: '开盘区间突破', desc: '突破/跌破9:30-10:00高低点区间' },
  { key: 'day_extreme', label: '日内高低点', desc: '逼近当日振幅上下沿，高抛低吸' },
  { key: 'volume_divergence', label: '量价背离', desc: '创新高/新低但量能萎缩，反转倾向' },
]

function BudgetField({ value, disabled, onChange }: {
  value: string
  disabled?: boolean
  onChange: (value: string) => void
}) {
  const mode = value === '-1' ? 'dynamic' : value === '0' ? 'unlimited' : 'fixed'
  const style = 'mt-1 w-full min-w-0 bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground disabled:opacity-50'
  return (
    <div className="flex gap-2">
      <select aria-label="日信号预算模式" className={style} disabled={disabled} value={mode}
        onChange={(e) => onChange(e.target.value === 'dynamic' ? '-1' : e.target.value === 'unlimited' ? '0' : '8')}>
        <option value="dynamic">按市场分时释放</option>
        <option value="fixed">固定每日上限</option>
        <option value="unlimited">不限</option>
      </select>
      {mode === 'fixed' && (
        <input aria-label="固定每日信号上限" type="number" min="1" max="1000" step="1"
          className={style} disabled={disabled} value={value}
          onChange={(e) => onChange(e.target.value)} />
      )}
    </div>
  )
}

function ConfigCard({ config, onDone }: { config: TSignalConfig; onDone?: () => void }) {
  const qc = useQueryClient()
  const [draft, setDraft] = useState<ConfigDraft>(() => toDraft(config))
  const [error, setError] = useState<string | null>(null)
  const dirty = useMemo(() => JSON.stringify(draft) !== JSON.stringify(toDraft(config)), [draft, config])
  const mutation = useMutation({
    mutationFn: (patch: Partial<TSignalConfig>) => tSignalApi.putConfig(patch),
    onSuccess: (next) => {
      setError(null)
      qc.setQueryData(configKey(), next)
      void qc.invalidateQueries({ queryKey: [...QK, 'signals', 'recent'] })
      onDone?.()
    },
    onError: (e) => setError(e instanceof Error ? e.message : '保存失败'),
  })
  const resetMutation = useMutation({
    mutationFn: () => tSignalApi.resetConfig(),
    onSuccess: (next) => {
      setError(null)
      setDraft(toDraft(next))
      qc.setQueryData(configKey(), next)
      void qc.invalidateQueries({ queryKey: [...QK, 'signals', 'recent'] })
      onDone?.()
    },
    onError: (e) => setError(e instanceof Error ? e.message : '恢复默认失败'),
  })
  const pending = mutation.isPending || resetMutation.isPending
  const resetDefaults = () => {
    if (!confirm('恢复默认配置将重置全局参数并清除所有单票覆盖，确认继续？')) return
    resetMutation.mutate()
  }
  const save = () => {
    if (!draft.max_daily_signals_per_symbol) {
      setError('请输入每日信号上限')
      return
    }
    mutation.mutate({
      price_change_pct_threshold: Number(draft.price_change_pct_threshold),
      volume_ratio_threshold: Number(draft.volume_ratio_threshold),
      big_order_imbalance_threshold: Number(draft.big_order_imbalance_threshold) / 100,
      cooldown_seconds: Number(draft.cooldown_seconds),
      signal_score_threshold: Number(draft.signal_score_threshold),
      min_symbol_interval_sec: Number(draft.min_symbol_interval_sec),
      max_daily_signals_per_symbol: Number(draft.max_daily_signals_per_symbol),
      trade_mode: draft.trade_mode, risk: draft.risk,
      managed_vwap: draft.managed_vwap,
      auto_push_to_feishu: draft.auto_push_to_feishu,
      strategies: draft.strategies,
    })
  }
  const toggleStrategy = (key: string) => {
    setDraft((d) => ({
      ...d,
      strategies: d.strategies.includes(key)
        ? d.strategies.filter((s) => s !== key)
        : [...d.strategies, key],
    }))
  }
  return (
    <div className="p-4">
      <div className="flex items-center gap-2 mb-3">
        <Settings2 className="h-4 w-4 text-accent" />
        <h2 className="text-sm font-medium text-foreground">信号策略</h2>
      </div>
      <label className="text-xs">默认交易模式<select className={riskField} value={draft.trade_mode}
        onChange={e => setDraft({...draft, trade_mode: e.target.value as ConfigDraft['trade_mode'], managed_vwap: true})}>
        <option value="base">底仓做 T · 允许先买或先卖</option><option value="day">空仓日内 · 只先买，限当日回转</option>
      </select></label>
      <RiskSettings value={draft.risk} onChange={risk => setDraft({...draft, risk})} />
      <label className="flex items-center gap-2 text-xs mb-3">
        <input type="checkbox" checked={draft.managed_vwap} disabled={pending || draft.trade_mode === 'day'}
          onChange={e => setDraft(d => ({ ...d, managed_vwap: e.target.checked }))} />
        分市场 VWAP 与成交闭环 · 日内模式自动启用。关闭回到旧版双 VWAP，已登记仓位继续跟踪
      </label>
      {/* 策略多选：勾选哪些算法，盘中就实时计算哪些信号 */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-2 mb-3">
        {STRATEGY_OPTIONS.map((s) => {
          const checked = draft.strategies.includes(s.key)
          return (
            <label
              key={s.key}
              className={`flex items-start gap-2 px-3 py-2 rounded-btn border cursor-pointer ${
                checked ? 'bg-accent/10 border-accent/40' : 'bg-elevated border-border'
              }`}
            >
              <input
                type="checkbox"
                className="mt-0.5"
                checked={checked}
                onChange={() => toggleStrategy(s.key)}
              />
              <span className="min-w-0">
                <span className="block text-xs font-medium text-foreground">{s.label}</span>
                <span className="block text-[11px] text-muted">{s.desc}</span>
              </span>
            </label>
          )
        })}
      </div>
      <label
        className={`flex items-start gap-2 px-3 py-2 mb-3 rounded-btn border cursor-pointer ${
          draft.auto_push_to_feishu ? 'bg-accent/10 border-accent/40' : 'bg-elevated border-border'
        }`}
      >
        <input
          type="checkbox"
          className="mt-0.5"
          checked={draft.auto_push_to_feishu}
          onChange={(e) => setDraft({ ...draft, auto_push_to_feishu: e.target.checked })}
        />
        <span className="min-w-0">
          <span className="block text-xs font-medium text-foreground">是否发送外部消息（飞书）</span>
          <span className="block text-[11px] text-muted">
            关闭后信号仍会正常生成、落库并显示在本地页面，但不会推送到飞书群；本地测试时可先关闭，避免打扰群成员。单票可在持仓列表的配置弹窗中单独覆盖此开关。
          </span>
        </span>
      </label>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <label className="block">
          <span className="text-xs text-muted">涨跌幅阈值 (%)</span>
          <input
            type="number" step="0.1" min="0.1"
            value={draft.price_change_pct_threshold}
            onChange={(e) => setDraft({ ...draft, price_change_pct_threshold: e.target.value })}
            className="mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent"
          />
        </label>
        <label className="block">
          <span className="text-xs text-muted">量比阈值 (x)</span>
          <input
            type="number" step="0.1" min="1"
            value={draft.volume_ratio_threshold}
            onChange={(e) => setDraft({ ...draft, volume_ratio_threshold: e.target.value })}
            className="mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent"
          />
        </label>
        <label className="block">
          <span className="text-xs text-muted">买卖盘失衡阈值 (%)</span>
          <input
            type="number" step="1" min="1" max="99"
            value={draft.big_order_imbalance_threshold}
            onChange={(e) => setDraft({ ...draft, big_order_imbalance_threshold: e.target.value })}
            className="mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent"
          />
        </label>
        <label className="block">
          <span className="text-xs text-muted">Cooldown (秒)</span>
          <input
            type="number" step="1" min="0" max="3600"
            value={draft.cooldown_seconds}
            onChange={(e) => setDraft({ ...draft, cooldown_seconds: e.target.value })}
            className="mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent"
          />
        </label>
        <label className="block">
          <span className="text-xs text-muted">共振评分阈值 (0-100, 0=不过滤)</span>
          <input
            type="number" step="5" min="0" max="100"
            value={draft.signal_score_threshold}
            onChange={(e) => setDraft({ ...draft, signal_score_threshold: e.target.value })}
            className="mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent"
          />
        </label>
        <label className="block">
          <span className="text-xs text-muted">信号最小间隔 (秒, 同标的买卖都算)</span>
          <input
            type="number" step="10" min="0" max="1800"
            value={draft.min_symbol_interval_sec}
            onChange={(e) => setDraft({ ...draft, min_symbol_interval_sec: e.target.value })}
            className="mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent"
          />
        </label>
        <div>
          <span className="text-xs text-muted">日信号预算（每标的）</span>
          <BudgetField value={draft.max_daily_signals_per_symbol}
            onChange={(value) => setDraft({ ...draft, max_daily_signals_per_symbol: value })} />
        </div>
      </div>
      {draft.max_daily_signals_per_symbol === '-1' && (
        <p className="mt-2 text-xs leading-5 text-muted">
          早盘 / 中盘 / 尾盘新增额度：A 股 3 / 3 / 2，港股 3 / 4 / 3，美股 4 / 5 / 3。
          当地 10:30 释放中盘额度，A 股 14:00、港美股 15:00 释放尾盘额度。未用额度当日顺延。
        </p>
      )}
      {error && <p className="mt-2 text-xs text-warn flex items-center gap-1.5"><AlertTriangle className="h-3.5 w-3.5" /> {error}</p>}
      <div className="mt-3 flex items-center justify-end gap-2">
        <button
          type="button" onClick={resetDefaults}
          disabled={pending}
          className="inline-flex items-center h-8 px-3 rounded-btn text-xs text-warn hover:bg-warn/10 disabled:opacity-50"
        >
          {resetMutation.isPending ? '恢复中...' : '恢复默认'}
        </button>
        <button
          type="button" onClick={() => { setDraft(toDraft(config)); onDone?.() }}
          disabled={!dirty || pending}
          className="inline-flex items-center h-8 px-3 rounded-btn text-xs text-secondary hover:bg-elevated disabled:opacity-50"
        >
          还原
        </button>
        <button
          type="button" onClick={save}
          disabled={!dirty || pending}
          className="inline-flex items-center h-8 px-3 rounded-btn bg-accent text-xs text-white hover:bg-accent/90 disabled:opacity-50"
        >
          {mutation.isPending ? '保存中...' : '保存配置'}
        </button>
      </div>
    </div>
  )
}

type NumericOverrideKey =
  | 'price_change_pct_threshold'
  | 'volume_ratio_threshold'
  | 'big_order_imbalance_threshold'
  | 'signal_score_threshold'
  | 'cooldown_seconds'
  | 'min_symbol_interval_sec'
  | 'max_daily_signals_per_symbol'

const OVERRIDE_FIELDS: Array<{
  key: NumericOverrideKey
  label: string
  step: string
  min: string
  max?: string
  scale: number
}> = [
  { key: 'price_change_pct_threshold', label: '涨跌幅阈值 (%)', step: '0.1', min: '0.1', scale: 1 },
  { key: 'volume_ratio_threshold', label: '量比阈值 (x)', step: '0.1', min: '1', scale: 1 },
  { key: 'big_order_imbalance_threshold', label: '买卖盘失衡阈值 (%)', step: '1', min: '1', max: '99', scale: 100 },
  { key: 'signal_score_threshold', label: '共振评分阈值 (0-100, 0=不过滤)', step: '5', min: '0', max: '100', scale: 1 },
  { key: 'cooldown_seconds', label: 'Cooldown (秒)', step: '1', min: '0', max: '3600', scale: 1 },
  { key: 'min_symbol_interval_sec', label: '信号最小间隔 (秒)', step: '10', min: '0', max: '1800', scale: 1 },
  { key: 'max_daily_signals_per_symbol', label: '日信号预算 (每标的/天)', step: '1', min: '0', max: '200', scale: 1 },
]

const globalDisplay = (config: TSignalConfig, key: NumericOverrideKey): string => {
  const scale = OVERRIDE_FIELDS.find((f) => f.key === key)?.scale ?? 1
  return String(Math.round(Number(config[key]) * scale * 100) / 100)
}

type OverrideDraft = Record<NumericOverrideKey, { on: boolean; value: string }>

function SymbolConfigDialog({
  symbol,
  name,
  config,
  onClose,
}: {
  symbol: string
  name: string
  config: TSignalConfig
  onClose: () => void
}) {
  const qc = useQueryClient()
  const existing = config.symbol_overrides?.[symbol] ?? {}
  const [mode, setMode] = useState<string>(existing.trade_mode ?? '')
  const [asset, setAsset] = useState<string>(existing.trade_asset ?? '')
  const [lot, setLot] = useState(String(existing.trade_lot ?? 100))
  const [cross, setCross] = useState(existing.cross_border ?? false)
  const hasExisting = Object.keys(existing).length > 0
  const [overrideStrategies, setOverrideStrategies] = useState(existing.strategies !== undefined)
  const [strategies, setStrategies] = useState<string[]>([...(existing.strategies ?? config.strategies ?? [])])
  const [overridePush, setOverridePush] = useState(existing.auto_push_to_feishu !== undefined)
  const [pushToFeishu, setPushToFeishu] = useState(
    existing.auto_push_to_feishu ?? config.auto_push_to_feishu !== false,
  )
  const [fields, setFields] = useState<OverrideDraft>(() => {
    const out = {} as OverrideDraft
    for (const f of OVERRIDE_FIELDS) {
      const v = existing[f.key]
      out[f.key] = {
        on: v !== undefined,
        value:
          v !== undefined
            ? String(Math.round(Number(v) * f.scale * 100) / 100)
            : globalDisplay(config, f.key),
      }
    }
    return out
  })
  const [error, setError] = useState<string | null>(null)
  const mutation = useMutation({
    mutationFn: (ov: SymbolOverride) => tSignalApi.putPositionConfig(symbol, ov),
    onSuccess: (next) => {
      setError(null)
      qc.setQueryData(configKey(), next)
      void qc.invalidateQueries({ queryKey: [...QK, 'signals', 'recent'] })
      onClose()
    },
    onError: (e) => setError(e instanceof Error ? e.message : '保存失败'),
  })
  const save = () => {
    const payload: SymbolOverride = {}
    if (mode) payload.trade_mode = mode as SymbolOverride['trade_mode']
    if (asset) payload.trade_asset = asset as SymbolOverride['trade_asset']
    if (symbol.endsWith('.HK')) payload.trade_lot = Number(lot)
    if (cross) payload.cross_border = true
    if (overrideStrategies) payload.strategies = [...strategies]
    if (overridePush) payload.auto_push_to_feishu = pushToFeishu
    for (const f of OVERRIDE_FIELDS) {
      const st = fields[f.key]
      if (!st.on) continue
      const raw = Number(st.value)
      if (!st.value || !Number.isFinite(raw)) {
        setError(`${f.label} 请输入有效数字`)
        return
      }
      payload[f.key] = raw / f.scale
    }
    mutation.mutate(payload)
  }
  const toggleStrategy = (key: string) => {
    setStrategies((prev) => (prev.includes(key) ? prev.filter((s) => s !== key) : [...prev, key]))
  }
  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/60" onClick={onClose}>
      <div
        className="bg-surface border border-border rounded-card p-5 w-[600px] max-w-[calc(100vw-32px)] max-h-[85vh] overflow-auto shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-1">
          <h3 className="text-sm font-medium text-foreground flex items-center gap-2">
            <Settings2 className="h-4 w-4 text-accent" />
            单票配置 · {name || symbol}
          </h3>
          <button
            type="button"
            onClick={onClose}
            className="h-7 w-7 grid place-items-center rounded-btn text-muted hover:bg-elevated hover:text-foreground"
            aria-label="关闭"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <p className="text-[11px] text-muted mb-3">
          {symbol} · 勾选的字段覆盖全局配置，未勾选跟随全局；保存后立即生效。
        </p>
        <div className="grid grid-cols-2 gap-2 text-xs mb-3">
          <label>交易模式<select className={riskField} value={mode} onChange={e => setMode(e.target.value)}>
            <option value="">跟随全局</option><option value="base">底仓做 T</option><option value="day">空仓日内</option>
          </select></label>
          <label>交易品种<select className={riskField} value={asset} onChange={e => setAsset(e.target.value)}>
            <option value="">跟随行情（请核对）</option><option value="stock">股票 / 美股 ETF</option>
            {!symbol.endsWith('.US') && <option value="etf">ETF（境内 T+1）</option>}
            {!symbol.endsWith('.US') && !symbol.endsWith('.HK') && <><option value="etf_t0">ETF T+0</option><option value="bond">可转债</option></>}
          </select></label>
          {symbol.endsWith('.HK') && <label>港股每手股数<input type="number" className={riskField} value={lot} onChange={e => setLot(e.target.value)} /></label>}
          <label><input type="checkbox" checked={cross} onChange={e => setCross(e.target.checked)} /> 跨境 ETF（境内 T+0 ETF 自动过滤）</label>
        </div>
        <div className="mb-3 rounded-btn border border-border bg-elevated/30 p-2.5">
          <label className="flex items-center gap-2 text-xs font-medium text-foreground cursor-pointer">
            <input
              type="checkbox"
              checked={overridePush}
              onChange={(e) => {
                setOverridePush(e.target.checked)
                if (e.target.checked && existing.auto_push_to_feishu === undefined) {
                  setPushToFeishu(config.auto_push_to_feishu !== false)
                }
              }}
            />
            <span className="min-w-0 flex-1">单独配置是否发送外部消息（飞书）</span>
            <span className="text-[10px] text-muted shrink-0">
              全局：{config.auto_push_to_feishu !== false ? '发送' : '不发送'}
            </span>
          </label>
          {overridePush && (
            <label className="mt-2 flex items-start gap-2 text-xs cursor-pointer">
              <input
                type="checkbox"
                className="mt-0.5"
                checked={pushToFeishu}
                onChange={(e) => setPushToFeishu(e.target.checked)}
              />
              <span className="min-w-0">
                <span className="block text-foreground">
                  {pushToFeishu ? '发送飞书消息' : '不发送飞书消息（仅页面显示）'}
                </span>
                <span className="block text-[11px] text-muted leading-relaxed">
                  关闭后本标的信号仍正常生成、落库并显示在分时决策页面，只是不推送飞书群；勾选后以本标的设置为准。
                </span>
              </span>
            </label>
          )}
        </div>
        <div className="mb-3">
          <label className="flex items-center gap-2 text-xs font-medium text-foreground mb-2 cursor-pointer">
            <input
              type="checkbox"
              checked={overrideStrategies}
              onChange={(e) => setOverrideStrategies(e.target.checked)}
            />
            单独配置策略 (不勾选 = 跟随全局 {(config.strategies ?? []).length} 个策略)
          </label>
          {overrideStrategies && (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
              {STRATEGY_OPTIONS.map((s) => {
                const checked = strategies.includes(s.key)
                return (
                  <label
                    key={s.key}
                    className={`flex items-start gap-2 px-2.5 py-1.5 rounded-btn border cursor-pointer ${
                      checked ? 'bg-accent/10 border-accent/40' : 'bg-elevated border-border'
                    }`}
                  >
                    <input
                      type="checkbox"
                      className="mt-0.5"
                      checked={checked}
                      onChange={() => toggleStrategy(s.key)}
                    />
                    <span className="min-w-0">
                      <span className="block text-xs font-medium text-foreground">{s.label}</span>
                      <span className="block text-[11px] text-muted">{s.desc}</span>
                    </span>
                  </label>
                )
              })}
            </div>
          )}
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
          {OVERRIDE_FIELDS.map((f) => {
            const st = fields[f.key]
            return (
              <div
                key={f.key}
                className={`rounded-btn border px-2.5 py-2 ${
                  st.on ? 'border-accent/40 bg-accent/5' : 'border-border bg-elevated/40'
                }`}
              >
                <label className="flex items-center gap-2 text-xs text-foreground cursor-pointer">
                  <input
                    type="checkbox"
                    checked={st.on}
                    onChange={(e) =>
                      setFields((prev) => ({
                        ...prev,
                        [f.key]: { ...prev[f.key], on: e.target.checked },
                      }))
                    }
                  />
                  <span className="min-w-0 flex-1">{f.label}</span>
                  <span className="text-[10px] text-muted shrink-0">全局 {f.key === 'max_daily_signals_per_symbol' && config[f.key] === -1 ? '分时释放' : globalDisplay(config, f.key)}</span>
                </label>
                {f.key === 'max_daily_signals_per_symbol' ? (
                  <BudgetField value={st.value} disabled={!st.on}
                    onChange={(value) => setFields((prev) => ({
                      ...prev, [f.key]: { ...prev[f.key], value },
                    }))} />
                ) : (
                  <input
                    type="number"
                    step={f.step}
                    min={f.min}
                    max={f.max}
                    disabled={!st.on}
                    value={st.value}
                    placeholder={globalDisplay(config, f.key)}
                    onChange={(e) =>
                      setFields((prev) => ({
                        ...prev,
                        [f.key]: { ...prev[f.key], value: e.target.value },
                      }))
                    }
                    className="mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent disabled:opacity-50"
                  />
                )}
              </div>
            )
          })}
        </div>
        {error && (
          <p className="mt-2 text-xs text-warn flex items-center gap-1.5">
            <AlertTriangle className="h-3.5 w-3.5" /> {error}
          </p>
        )}
        <div className="mt-4 flex items-center justify-between gap-2">
          <button
            type="button"
            disabled={!hasExisting || mutation.isPending}
            onClick={() => {
              setError(null)
              mutation.mutate({})
            }}
            className="inline-flex items-center h-8 px-3 rounded-btn text-xs text-secondary hover:bg-elevated disabled:opacity-50"
          >
            清除覆盖 (跟随全局)
          </button>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={mutation.isPending}
              className="inline-flex items-center h-8 px-3 rounded-btn border border-border bg-elevated text-xs text-foreground hover:bg-elevated/70 disabled:opacity-50"
            >
              取消
            </button>
            <button
              type="button"
              onClick={save}
              disabled={mutation.isPending}
              className="inline-flex items-center h-8 px-3 rounded-btn bg-accent text-xs text-white hover:bg-accent/90 disabled:opacity-50"
            >
              {mutation.isPending ? '保存中...' : '保存单票配置'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}

function PositionRow({
  symbol,
  name,
  enabled,
  active,
  dataStatus,
  hasOverride,
  pushMuted,
  onSelect,
  onToggleEnabled,
  onOpenConfig,
  onRemove,
}: {
  symbol: string
  name: string
  enabled: boolean
  active: boolean
  dataStatus: 'ok' | 'failed' | 'never'
  hasOverride: boolean
  pushMuted: boolean
  onSelect: () => void
  onToggleEnabled: () => void
  onOpenConfig: () => void
  onRemove: () => void
}) {
  const {
    attributes, listeners, setNodeRef, transform, transition, isDragging,
  } = useSortable({ id: symbol })
  const rowRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    if (active) rowRef.current?.scrollIntoView({ block: 'nearest' })
  }, [active])
  // 拉取状态点: 绿=拉到 / 红=失败 / 灰=未拉过; 鼠标悬停给原因提示
  const statusDot = (() => {
    if (dataStatus === 'ok') {
      return { color: 'bg-bull', title: '正常拉取数据' }
    }
    if (dataStatus === 'failed') {
      return { color: 'bg-warn', title: '拉取失败 — 请检查代码是否正确 (如 A 股应是 300308.SZ 不是 03308.HK)' }
    }
    return { color: 'bg-muted-foreground/40', title: '尚未拉取 (启动监控或等待下一轮)' }
  })()
  return (
    <div
      ref={(node) => {
        setNodeRef(node)
        rowRef.current = node
      }}
      style={{
        transform: CSS.Transform.toString(transform),
        transition,
        zIndex: isDragging ? 10 : undefined,
      }}
      className={`relative h-[54px] flex items-center gap-1.5 md:gap-2 px-2 md:px-3 border-b border-border last:border-b-0 cursor-pointer hover:bg-elevated/50 ${
        active ? 'bg-accent/10' : ''
      } ${isDragging ? 'bg-elevated shadow-lg' : ''}`}
      onClick={onSelect}
    >
      <span
        {...attributes}
        {...listeners}
        onClick={(e) => e.stopPropagation()}
        className="shrink-0 -ml-1 p-0.5 text-muted hover:text-foreground cursor-grab active:cursor-grabbing touch-none"
        title="按住拖动调整顺序"
      >
        <GripVertical className="h-3.5 w-3.5" />
      </span>
      <button
        type="button"
        onClick={(e) => { e.stopPropagation(); onToggleEnabled() }}
        className={`shrink-0 inline-flex items-center h-6 px-2 rounded-full text-[11px] border ${
          enabled ? 'bg-bull/10 border-bull/30 text-bull' : 'bg-elevated border-border text-muted'
        }`}
        title={enabled
            ? '点击停止本标的监控 (全局线程保持运行)'
            : '点击启用本标的监控 (需全局线程已启动)'}
      >
        {enabled ? '监控中' : '已暂停'}
      </button>
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2 min-w-0">
          <span
            className={`inline-block w-1.5 h-1.5 rounded-full shrink-0 ${statusDot.color}`}
            title={statusDot.title}
          />
          <span className="font-medium text-foreground truncate">{name || symbol}</span>
          {hasOverride && (
            <span
              className="shrink-0 px-1 rounded bg-accent/10 text-accent text-[10px]"
              title="已设置单票配置覆盖 (优先于全局配置)"
            >
              单票
            </span>
          )}
          {pushMuted && (
            <span
              className="shrink-0 px-1 rounded bg-muted/40 text-muted text-[10px]"
              title="本标的已关闭飞书推送，信号仍会在本页生成和显示"
            >
              免打扰
            </span>
          )}
        </div>
        <div className="text-xs text-muted">{symbol}</div>
      </div>
      <button
        type="button"
        onClick={(e) => { e.stopPropagation(); onOpenConfig() }}
        className="h-7 w-7 grid place-items-center rounded-btn text-muted hover:bg-elevated hover:text-accent"
        title="单票配置 (覆盖全局阈值/策略)"
      >
        <Settings2 className="h-3.5 w-3.5" />
      </button>
      <button
        type="button"
        onClick={(e) => { e.stopPropagation(); if (confirm(`移除 ${name || symbol}?`)) onRemove() }}
        className="h-7 w-7 grid place-items-center rounded-btn text-muted hover:bg-elevated hover:text-warn"
        title="移除"
      >
        <Trash2 className="h-3.5 w-3.5" />
      </button>
      <ChevronRight className="hidden sm:block h-4 w-4 text-muted shrink-0" />
    </div>
  )
}

export function PositionTPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const selectedSymbol = searchParams.get('symbol') || ''
  const setSelectedSymbol = (s: string) => {
    const next = new URLSearchParams(searchParams)
    if (s) next.set('symbol', s)
    else next.delete('symbol')
    setSearchParams(next, { replace: true })
  }
  const [addOpen, setAddOpen] = useState(false)
  const [replayOpen, setReplayOpen] = useState(false)
  const [costOpen, setCostOpen] = useState(false)
  // 单票配置弹窗目标标的 (null = 关闭)
  const [configSymbol, setConfigSymbol] = useState<string | null>(null)
  // 点击「今日信号」时展示该条完整判定依据（列表里 detail 被截断）
  // 用 sessionStorage 记住当前定位的信号：刷新同一标签页后浮窗与分时紫色高亮仍保留
  const DETAIL_SIGNAL_KEY = 'positionT.detailSignal'
  const [detailSignal, setDetailSignal] = useState<TSignalItem | null>(() => {
    try {
      const raw = sessionStorage.getItem(DETAIL_SIGNAL_KEY)
      if (!raw) return null
      const v = JSON.parse(raw) as TSignalItem
      return v && typeof v.symbol === 'string' && typeof v.ts_ms === 'number' ? v : null
    } catch {
      return null
    }
  })
  useEffect(() => {
    try {
      if (detailSignal) sessionStorage.setItem(DETAIL_SIGNAL_KEY, JSON.stringify(detailSignal))
      else sessionStorage.removeItem(DETAIL_SIGNAL_KEY)
    } catch {
      // ignore
    }
  }, [detailSignal])
  // 信号详情浮窗位置（默认更靠左上角，避免遮挡持仓列表；可拖动并限制在视口内）
  const [detailPos, setDetailPos] = useState({ x: 8, y: 8 })
  const detailCardRef = useRef<HTMLDivElement>(null)
  const detailDragRef = useRef<{ startX: number; startY: number; originX: number; originY: number } | null>(null)
  // 今日信号按股票筛选（'all' = 全部）；持久化，刷新后保持上次筛选的标的
  const SIGNAL_FILTER_KEY = 'positionT.signalFilter'
  const [signalFilter, setSignalFilterState] = useState<string>(() => {
    try {
      return localStorage.getItem(SIGNAL_FILTER_KEY) || 'all'
    } catch {
      return 'all'
    }
  })
  const setSignalFilter = (v: string) => {
    setSignalFilterState(v)
    try {
      if (v === 'all') localStorage.removeItem(SIGNAL_FILTER_KEY)
      else localStorage.setItem(SIGNAL_FILTER_KEY, v)
    } catch {
      // ignore
    }
  }
  // 单股分时图当前展示的美股时段（由 EChartsIntraday 同步），用于让「今日信号」跟随当前时段
  const [usChartSession, setUsChartSession] = useState<{ symbol: string; session: UsSessionKey } | null>(null)
  useEffect(() => {
    const onSession = (evt: Event) => {
      const d = (evt as CustomEvent<{ symbol?: string; session?: UsSessionKey }>).detail
      if (!d?.symbol || !d.session) return
      setUsChartSession((prev) =>
        prev && prev.symbol.toUpperCase() === d.symbol!.toUpperCase() && prev.session === d.session
          ? prev
          : { symbol: d.symbol!, session: d.session! },
      )
    }
    window.addEventListener('tf-us-session-change', onSession)
    return () => window.removeEventListener('tf-us-session-change', onSession)
  }, [])
  // 手机布局：列表/行情分页，避免纵向堆叠过长
  const [mobilePane, setMobilePane] = useState<'list' | 'chart'>('list')
  const [isNarrow, setIsNarrow] = useState(() => (
    typeof window !== 'undefined' && window.matchMedia('(max-width: 767px)').matches
  ))
  // 信号配置弹层：默认收起，点击右上角「信号配置」打开；保存/还原后自动收起
  const [configOpen, setConfigOpen] = useState(false)
  // 分时专注模式：做 T 更关注分时，默认只显示分时图（占满右栏）；
  // 打开开关后恢复「左日K + 右分时」并排。偏好持久化到 localStorage。
  const [showDailyK, setShowDailyK] = useState(() => {
    try {
      return localStorage.getItem('positionT.showDailyK') === '1'
    } catch {
      return false
    }
  })
  // ── 多股同列 ──
  // 布局（列×行，可选 1..5 行列，按截图式网格选择器自由指定）、是否处于多股同列视图、
  // 勾选置顶（首页优先显示）与拖拽交换后的显示顺序，全部持久化到 localStorage
  const [gridMode, setGridMode] = useState(() => {
    try { return localStorage.getItem('positionT.gridMode') === '1' } catch { return false }
  })
  const [gridCols, setGridCols] = useState(() => {
    try { return clampInt(localStorage.getItem('positionT.gridCols'), 1, 5, 2) } catch { return 2 }
  })
  const [gridRows, setGridRows] = useState(() => {
    try { return clampInt(localStorage.getItem('positionT.gridRows'), 1, 5, 2) } catch { return 2 }
  })
  const [gridPinned, setGridPinned] = useState<string[]>(() => {
    try { return parseJsonStringArray(localStorage.getItem('positionT.gridPinned')) } catch { return [] }
  })
  const [gridOrder, setGridOrder] = useState<string[]>(() => {
    try { return parseJsonStringArray(localStorage.getItem('positionT.gridOrder')) } catch { return [] }
  })
  // 已保存的组合（如「美股」「AH股」）：别名 + 行列 + 置顶选股 + 拖拽顺序，
  // 点选即可一键恢复，不必每次重新勾选；激活组合之后手动改动会标记「已改」并可覆盖保存
  const [gridPresets, setGridPresets] = useState<GridPreset[]>(() => {
    try {
      return normalizeGridPresets(JSON.parse(localStorage.getItem('positionT.gridPresets') || '[]'))
    } catch {
      return []
    }
  })
  const [gridActivePresetId, setGridActivePresetId] = useState<string | null>(() => {
    try { return localStorage.getItem('positionT.gridPresetActive') || null } catch { return null }
  })
  const [gridResetPageKey, setGridResetPageKey] = useState(0)
  const [gridPickerOpen, setGridPickerOpen] = useState(false)
  const [gridHover, setGridHover] = useState<{ cols: number; rows: number } | null>(null)
  // 宽屏（lg 起才启用多股同列；窄屏仍为单股详情）
  const [isWide, setIsWide] = useState(() => (
    typeof window !== 'undefined' && window.matchMedia('(min-width: 1024px)').matches
  ))
  useEffect(() => {
    try { localStorage.setItem('positionT.gridMode', gridMode ? '1' : '0') } catch { /* ignore */ }
  }, [gridMode])
  useEffect(() => {
    try { localStorage.setItem('positionT.gridCols', String(gridCols)) } catch { /* ignore */ }
  }, [gridCols])
  useEffect(() => {
    try { localStorage.setItem('positionT.gridRows', String(gridRows)) } catch { /* ignore */ }
  }, [gridRows])
  useEffect(() => {
    try { localStorage.setItem('positionT.gridPinned', JSON.stringify(gridPinned)) } catch { /* ignore */ }
  }, [gridPinned])
  useEffect(() => {
    try { localStorage.setItem('positionT.gridOrder', JSON.stringify(gridOrder)) } catch { /* ignore */ }
  }, [gridOrder])
  useEffect(() => {
    try { localStorage.setItem('positionT.gridPresets', JSON.stringify(gridPresets)) } catch { /* ignore */ }
  }, [gridPresets])
  useEffect(() => {
    try {
      if (gridActivePresetId) localStorage.setItem('positionT.gridPresetActive', gridActivePresetId)
      else localStorage.removeItem('positionT.gridPresetActive')
    } catch { /* ignore */ }
  }, [gridActivePresetId])
  // 组合后端持久化：挂载时拉取后端组合（换浏览器/清缓存不丢、多设备一致）；
  // 后端为空而本地已有旧组合 → 自动迁移上去；之后任何改动防抖写回后端。
  // localStorage 继续保留为本地缓存/后端不可用时的兜底。
  const gridPresetSyncedRef = useRef(false)
  const gridPresetLocalRef = useRef<{ presets: GridPreset[]; activeId: string | null }>({
    presets: gridPresets,
    activeId: gridActivePresetId,
  })
  gridPresetLocalRef.current = { presets: gridPresets, activeId: gridActivePresetId }
  useEffect(() => {
    let cancelled = false
    tSignalApi.getGridPresets()
      .then((res) => {
        if (cancelled) return
        const remote = normalizeGridPresets(res?.presets ?? [])
        if (remote.length > 0) {
          setGridPresets(remote)
          const aid = typeof res?.active_id === 'string'
            && remote.some((p) => p.id === res.active_id)
            ? res.active_id
            : null
          setGridActivePresetId(aid)
        } else {
          const local = gridPresetLocalRef.current
          if (local.presets.length > 0) {
            void tSignalApi.putGridPresets({
              presets: local.presets,
              active_id: local.activeId,
            }).catch(() => { /* 后端不可用：本地缓存仍保留 */ })
          }
        }
        gridPresetSyncedRef.current = true
      })
      .catch(() => {
        // 后端不可用：退回纯 localStorage 行为
        gridPresetSyncedRef.current = true
      })
    return () => { cancelled = true }
  }, [])
  useEffect(() => {
    if (!gridPresetSyncedRef.current) return
    const timer = window.setTimeout(() => {
      void tSignalApi.putGridPresets({
        presets: gridPresets,
        active_id: gridActivePresetId,
      }).catch(() => { /* 后端不可用：本地缓存仍保留 */ })
    }, 300)
    return () => window.clearTimeout(timer)
  }, [gridPresets, gridActivePresetId])
  useEffect(() => {
    if (gridActivePresetId && !gridPresets.some((p) => p.id === gridActivePresetId)) {
      setGridActivePresetId(null)
    }
  }, [gridActivePresetId, gridPresets])
  // 数据源视图：real 真实行情 / mock 测试页虚拟行情
  // 用 sessionStorage 持久化：刷新页面后保持在原视图（同一标签页内有效）
  const [dataSource, setDataSource] = useState<'real' | 'mock'>(() => {
    try {
      return sessionStorage.getItem('positionT.dataSource') === 'mock' ? 'mock' : 'real'
    } catch {
      return 'real'
    }
  })
  // 「工具测试」在菜单设置中被隐藏时：不展示 真实/Mock 切换，固定使用真实行情
  const mockSwitchHidden = useMockSwitchHidden()
  const activeSource: 'real' | 'mock' = mockSwitchHidden ? 'real' : dataSource
  const switchDataSource = (k: 'real' | 'mock') => {
    setDataSource(k)
    try {
      sessionStorage.setItem('positionT.dataSource', k)
    } catch {
      // sessionStorage 不可用时静默降级为纯内存 state
    }
  }

  const statusQ = useQuery({
    queryKey: statusKey(),
    queryFn: tSignalApi.status,
    refetchInterval: (q) => (q.state.data?.running ? 5000 : 15000),
  })
  // 免费实时行情测试页状态: 与其他页面共享同一 queryKey 与轮询节奏
  const frTestStatusQ = useFreeRealtimeTestStatus()
  const configQ = useQuery({ queryKey: configKey(), queryFn: tSignalApi.getConfig })
  const positionsQ = useQuery({
    queryKey: positionsKey(),
    queryFn: tSignalApi.listPositions,
    refetchInterval: 8000,
  })

  const qc = useQueryClient()
  const reorderPositions = useMutation({
    mutationFn: (symbols: string[]) => tSignalApi.reorderPositions(symbols),
    onMutate: async (symbols) => {
      await qc.cancelQueries({ queryKey: positionsKey() })
      const prev = qc.getQueryData<PositionListData>(positionsKey())
      if (prev) {
        const bySymbol = new Map(prev.items.map((item) => [item.symbol, item]))
        const items = symbols
          .map((sym) => bySymbol.get(sym))
          .filter((item): item is PositionListData['items'][number] => !!item)
        if (items.length === prev.items.length) {
          qc.setQueryData<PositionListData>(positionsKey(), { ...prev, items })
        }
      }
      return { prev }
    },
    onError: (_err, _symbols, ctx) => {
      if (ctx?.prev) qc.setQueryData<PositionListData>(positionsKey(), ctx.prev)
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: positionsKey() })
    },
  })
  const toggleEnabled = useMutation({
    mutationFn: ({ symbol, enabled }: { symbol: string; enabled: boolean }) =>
      tSignalApi.setPositionEnabled(symbol, enabled),
    onSuccess: () => void qc.invalidateQueries({ queryKey: positionsKey() }),
  })
  const remove = useMutation({
    mutationFn: (symbol: string) => tSignalApi.removePosition(symbol),
    onSuccess: (_data, deletedSymbol) => {
      void qc.invalidateQueries({ queryKey: positionsKey() })
      // 仅当删除的是当前选中标的时才清除 ?symbol=
      if (selectedSymbol === deletedSymbol) setSelectedSymbol('')
    },
  })

  // 分时图轮询节奏：跟随免费实时行情调度器/测试页循环（与超买超卖页同口径），
  // 不再用 t-signal 全局轮询状态做门控
  const intradayRefetchMs = useFreeRealtimeIntradayRefetchMs()
  // 今日信号列表（按当前 real/mock 数据源隔离；today=1 由服务端按行情交易日过滤，省流量）
  const signalsQ = useQuery({
    queryKey: signalsKey(activeSource),
    queryFn: () => tSignalApi.recent(300, undefined, true, activeSource),
    refetchInterval: intradayRefetchMs || 8000,
  })
  // 策略胜率统计（近 5 天，+15 分钟方向命中口径；60s 轮询一次即可）
  const statsQ = useQuery({
    queryKey: [...QK, 'stats'],
    queryFn: () => tSignalApi.stats(5),
    refetchInterval: 60_000,
  })
  const dailyRegimeQ = useQuery({
    queryKey: dailyRegimeKey(selectedSymbol),
    queryFn: () => tSignalApi.dailyRegime(selectedSymbol),
    enabled: !!selectedSymbol,
    refetchInterval: intradayRefetchMs || 30_000,
  })
  // 日期过滤完全由服务端 ?today=1 负责：mock 回放历史日期时服务端按
  // 回放交易日过滤，前端不能再按浏览器真实今天二次过滤（否则 18 号回放信号全被丢弃）。
  const reference = signalsQ.data?.iopv?.[selectedSymbol]
  const riskStatus = selectedSymbol.endsWith('.US') ? signalsQ.data?.us_risk_status : signalsQ.data?.risk_status
  const todaySignals = useMemo(() => signalsQ.data?.items ?? [], [signalsQ.data])
  // 分时图 B/S 标记单独取最近信号（不带 today=1）：美股全览轴展示最近多个交易日、
  // 单时段展示「最近一段」，需要包含上一交易日的信号；具体落在哪一天由
  // EChartsIntraday 按图表当前展示的交易日过滤，不会把昨日点位画到今天。
  const chartSignalsQ = useQuery({
    // 与多股同列共享同一份「最近信号」缓存（key/入参一致），避免各拉一遍
    queryKey: recentMarksKey(activeSource),
    queryFn: () => fetchRecentMarks(activeSource),
    enabled: !!selectedSymbol || gridMode,
    refetchInterval: intradayRefetchMs || 8000,
  })
  const chartSignals = chartSignalsQ.data?.items ?? todaySignals
  // 选中标的的 B/S 标记（有方向的信号才上图标；价格取信号触发时点的现价）
  const tradeMarks = useMemo(
    () => buildTradeMarks(chartSignals, selectedSymbol || undefined, detailSignal),
    [chartSignals, selectedSymbol, detailSignal],
  )
  const detailSideMeta = detailSignal ? signalSideMeta(detailSignal.side) : null
  const status = statusQ.data
  const config = configQ.data
  const positions = positionsQ.data?.items ?? []
  const positionSensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )
  const handlePositionDragEnd = (event: DragEndEvent) => {
    const { active, over } = event
    if (!over || active.id === over.id) return
    const ids = positions.map((p) => p.symbol)
    const oldIdx = ids.indexOf(String(active.id))
    const newIdx = ids.indexOf(String(over.id))
    if (oldIdx < 0 || newIdx < 0) return
    reorderPositions.mutate(arrayMove(ids, oldIdx, newIdx))
  }

  // ── 多股同列：显示顺序 / 勾选置顶 / 交换 / 布局切换 ──
  const gridActive = gridMode && isWide
  const gridCapacity = gridCols * gridRows
  // 有效顺序：以 gridOrder（勾选置顶与拖拽交换写入的显式顺序）为准，
  // 已移除的标的过滤掉、新加入的按列表顺序追加。
  // 注意：不能每次按「已勾选按列表顺序」重排，否则勾选置顶后拖拽交换会被覆盖（看起来拖不动）。
  const effectiveGridOrder = useMemo(() => {
    const posOrder = positions.map((p) => p.symbol)
    const pool = new Set(posOrder)
    const ordered = gridOrder.filter((sym) => pool.has(sym))
    const seen = new Set(ordered)
    for (const sym of posOrder) {
      if (!seen.has(sym)) ordered.push(sym)
    }
    return ordered
  }, [positions, gridOrder])
  const gridPinnedActive = useMemo(
    () => gridPinned.filter((sym) => positions.some((p) => p.symbol === sym)),
    [gridPinned, positions],
  )
  const gridItems = useMemo(
    () => effectiveGridOrder.map((sym) => ({
      symbol: sym,
      name: positions.find((p) => p.symbol === sym)?.name ?? '',
    })),
    [effectiveGridOrder, positions],
  )
  // 按新的勾选集合重建顺序：已勾选保留当前（含拖拽后）顺序，
  // 新勾选的按列表顺序插到置顶区末尾，未勾选的保留当前相对顺序
  const applyGridPins = (nextPins: string[]) => {
    const posOrder = positions.map((p) => p.symbol)
    const pinSet = new Set(nextPins)
    const prevPinned = new Set(gridPinned)
    const keptPinned = effectiveGridOrder.filter((sym) => pinSet.has(sym) && prevPinned.has(sym))
    const newlyPinned = posOrder.filter((sym) => pinSet.has(sym) && !prevPinned.has(sym))
    const rest = effectiveGridOrder.filter((sym) => !pinSet.has(sym))
    setGridPinned(nextPins)
    setGridOrder([...keptPinned, ...newlyPinned, ...rest])
  }
  const handleToggleGridPin = (symbol: string) => {
    const cur = gridPinned.filter((sym) => positions.some((p) => p.symbol === sym))
    if (cur.includes(symbol)) {
      applyGridPins(cur.filter((sym) => sym !== symbol))
    } else if (cur.length < gridCapacity) {
      applyGridPins([...cur, symbol])
    }
  }
  // 拖拽 = 交换：只互换这两个位置，其余格子不动
  const handleSwapGrid = (a: string, b: string) => {
    const arr = [...effectiveGridOrder]
    const i = arr.indexOf(a)
    const j = arr.indexOf(b)
    if (i < 0 || j < 0 || i === j) return
    ;[arr[i], arr[j]] = [arr[j], arr[i]]
    setGridOrder(arr)
  }
  const handleResetGridOrder = () => {
    setGridPinned([])
    setGridOrder([])
  }
  // ── 多股同列组合（保存/切换/覆盖/删除）──
  const gridActivePreset = useMemo(
    () => gridPresets.find((p) => p.id === gridActivePresetId) ?? null,
    [gridPresets, gridActivePresetId],
  )
  // 当前行列/置顶/顺序是否已偏离激活组合（新增持仓不计入「已改」）
  const gridActivePresetDirty = useMemo(() => {
    if (!gridActivePreset) return false
    if (gridActivePreset.cols !== gridCols || gridActivePreset.rows !== gridRows) return true
    const pool = new Set(positions.map((p) => p.symbol))
    const wantPinned = gridActivePreset.pinned.filter((sym) => pool.has(sym)).slice(0, gridCols * gridRows)
    if (wantPinned.length !== gridPinnedActive.length) return true
    if (wantPinned.some((sym, i) => gridPinnedActive[i] !== sym)) return true
    const wantOrder = gridActivePreset.order.filter((sym) => pool.has(sym))
    const wantSet = new Set(wantOrder)
    const curSeq = effectiveGridOrder.filter((sym) => wantSet.has(sym))
    if (curSeq.length !== wantOrder.length) return true
    return curSeq.some((sym, i) => sym !== wantOrder[i])
  }, [gridActivePreset, gridCols, gridRows, positions, gridPinnedActive, effectiveGridOrder])
  const handleApplyGridPreset = (preset: GridPreset) => {
    const pool = new Set(positions.map((p) => p.symbol))
    const cols = Math.min(5, Math.max(1, preset.cols))
    const rows = Math.min(5, Math.max(1, preset.rows))
    setGridCols(cols)
    setGridRows(rows)
    setGridPinned(preset.pinned.filter((sym) => pool.has(sym)).slice(0, cols * rows))
    setGridOrder(preset.order.filter((sym) => pool.has(sym)))
    setGridMode(true)
    setGridPickerOpen(false)
    setGridActivePresetId(preset.id)
    setGridResetPageKey((k) => k + 1)
  }
  const handleSaveGridPreset = (rawName: string, targetId?: string | null) => {
    const name = rawName.trim().slice(0, 24)
    if (!name) return
    const existing = targetId
      ? gridPresets.find((p) => p.id === targetId) ?? null
      : gridPresets.find((p) => p.name === name) ?? null
    const now = Date.now()
    const id = existing?.id ?? `p_${now.toString(36)}${Math.random().toString(36).slice(2, 5)}`
    const snapshot: GridPreset = {
      id,
      name: existing?.name ?? name,
      cols: gridCols,
      rows: gridRows,
      pinned: gridPinnedActive,
      order: effectiveGridOrder,
      updatedAt: now,
    }
    setGridPresets((prev) => (
      existing
        ? prev.map((p) => (p.id === id ? snapshot : p))
        : [...prev, snapshot].slice(-20)
    ))
    setGridActivePresetId(id)
  }
  const handleDeleteGridPreset = (id: string) => {
    setGridPresets((prev) => prev.filter((p) => p.id !== id))
    if (gridActivePresetId === id) setGridActivePresetId(null)
  }
  // 网格选择器预览（悬停优先）
  const gridPreview = gridHover ?? { cols: gridCols, rows: gridRows }

  // 多股同列占满主区域时收起最左侧的应用导航（退出/卸载时恢复原状态）
  useEffect(() => {
    if (!gridActive) return
    let prevNav: string | null = null
    try {
      prevNav = localStorage.getItem('tf-nav-collapsed')
      localStorage.setItem('tf-nav-collapsed', '1')
    } catch { /* ignore */ }
    window.dispatchEvent(new Event('tf-nav-collapse'))
    return () => {
      try {
        localStorage.setItem('tf-nav-collapsed', prevNav ?? '0')
      } catch { /* ignore */ }
      window.dispatchEvent(new Event('tf-nav-collapse'))
    }
  }, [gridActive])

  // ── 美股「今日信号」跟随当前时段 ──
  // 当前关注标的（筛选了单票就取该票，否则取右侧正在看的标的）为美股时：
  // 优先跟随单股分时当前选中的时段（盘前/盘中/盘后/夜盘/全览，由 EChartsIntraday 广播），
  // 否则按当前美东时间自动取所处时段；多股同列无单一时段，回退自动时段。
  const usAutoSession = usSessionOfTs(Date.now())
  const subjectUsSymbol = signalFilter !== 'all' ? signalFilter : selectedSymbol
  const subjectUsSession: UsSessionKey | null =
    subjectUsSymbol && marketOf(subjectUsSymbol) === 'US'
      ? (!gridActive && usChartSession && usChartSession.symbol.toUpperCase() === subjectUsSymbol.toUpperCase()
          ? usChartSession.session
          : usAutoSession)
      : null
  const usSessionLabel = subjectUsSession
    ? (US_SESSION_TABS.find((t) => t.key === subjectUsSession)?.label ?? '全览')
    : ''
  const usSessionFiltering = !!subjectUsSession && subjectUsSession !== 'all'

  const visibleTodaySignals = useMemo(() => {
    const hasUs = todaySignals.some((s) => marketOf(s.symbol) === 'US')
    if (!hasUs) return todaySignals
    const subjectUpper = (subjectUsSymbol ?? '').toUpperCase()
    return todaySignals.filter((s) => {
      if (marketOf(s.symbol) !== 'US') return true
      let session: UsSessionKey
      if (usSessionFiltering && s.symbol.toUpperCase() === subjectUpper) {
        session = subjectUsSession as UsSessionKey
      } else if (!gridActive && usChartSession && usChartSession.symbol.toUpperCase() === s.symbol.toUpperCase()) {
        session = usChartSession.session
      } else {
        session = usAutoSession
      }
      return session === 'all' || usSessionOfTs(s.ts_ms) === session
    })
  }, [todaySignals, subjectUsSymbol, subjectUsSession, usSessionFiltering, usChartSession, gridActive])

  const signalFilterOptions = useMemo(() => {
    const counts = new Map<string, number>()
    for (const s of visibleTodaySignals) {
      counts.set(s.symbol, (counts.get(s.symbol) ?? 0) + 1)
    }
    const seen = new Set<string>()
    const options: Array<{ symbol: string; label: string; count: number }> = []
    for (const p of positions) {
      if (seen.has(p.symbol)) continue
      seen.add(p.symbol)
      options.push({ symbol: p.symbol, label: p.name || p.symbol, count: counts.get(p.symbol) ?? 0 })
    }
    for (const s of visibleTodaySignals) {
      if (seen.has(s.symbol)) continue
      seen.add(s.symbol)
      options.push({ symbol: s.symbol, label: s.name || s.symbol, count: counts.get(s.symbol) ?? 0 })
    }
    return options
  }, [positions, visibleTodaySignals])

  const filteredSignals = useMemo(() => {
    const rows = signalFilter === 'all'
      ? visibleTodaySignals
      : visibleTodaySignals.filter((s) => s.symbol === signalFilter)
    return [...rows].sort(
      (a, b) => b.ts_ms - a.ts_ms || (b.score ?? 0) - (a.score ?? 0),
    )
  }, [visibleTodaySignals, signalFilter])

  const budgets = signalsQ.data?.budgets
  const selectedBudget = budgets?.[signalFilter === 'all' ? selectedSymbol : signalFilter]
  const budgetNotices = signalFilterOptions.flatMap((o) => {
    if (signalFilter !== 'all' && o.symbol !== signalFilter) return []
    const b = budgets?.[o.symbol]
    if (!b?.cap || b.used < b.cap) return []
    return [b.used >= b.total
      ? `${o.label} 今日额度已用完（${b.used}/${b.total}）`
      : `${o.label} 当前额度已用完（${b.used}/${b.cap}），当地 ${b.next_at} 释放下一批`]
  })

  // 持仓列表加载完成后再校验持久化的筛选标的，避免加载瞬间把上次筛选冲回「全部」
  useEffect(() => {
    if (!positionsQ.isSuccess) return
    if (signalFilter !== 'all' && !signalFilterOptions.some((o) => o.symbol === signalFilter)) {
      setSignalFilter('all')
    }
  }, [positionsQ.isSuccess, signalFilter, signalFilterOptions])

  // mock 循环停止后自动切回真实数据源，避免停在无数据的 mock 视图。
  // 注意：必须等测试页状态真正加载（isSuccess）后再判断，否则刷新瞬间
  // mock_running 还是 undefined，会把持久化的 Mock 视图错误地切回真实。
  useEffect(() => {
    if (frTestStatusQ.isSuccess && activeSource === 'mock' && !frTestStatusQ.data?.mock_running) {
      switchDataSource('real')
    }
  }, [frTestStatusQ.isSuccess, frTestStatusQ.data, activeSource])

  // 选中标的如果不在列表里 (被删了), 自动清空（useEffect 中执行，避免渲染期 setState）
  useEffect(() => {
    if (selectedSymbol && !positions.some((p) => p.symbol === selectedSymbol)) {
      setSelectedSymbol('')
    }
  }, [selectedSymbol, positions])

  // 记住上次查看的个股：URL 没有 ?symbol= 时（手动访问 /position-t）也能恢复
  useEffect(() => {
    if (!selectedSymbol) return
    try {
      localStorage.setItem('positionT.lastSymbol', selectedSymbol)
    } catch {
      // ignore
    }
  }, [selectedSymbol])

  // 默认选中: 优先恢复上次查看的标的，其次「监控中」的第一个，最后「已暂停」的第一个 ——
  // 进入页面即有详情可看, 不必手动点选 (用户清空 ?symbol= 后重新自动选回)
  useEffect(() => {
    if (!selectedSymbol && positions.length > 0) {
      let saved = ''
      try {
        saved = localStorage.getItem('positionT.lastSymbol') || ''
      } catch {
        saved = ''
      }
      const preferred = positions.find((p) => p.symbol === saved)
        ?? positions.find((p) => p.enabled)
        ?? positions[0]
      setSelectedSymbol(preferred.symbol)
    }
  }, [selectedSymbol, positions])

  useEffect(() => {
    const mq = window.matchMedia('(max-width: 767px)')
    const onChange = (event: MediaQueryListEvent) => setIsNarrow(event.matches)
    setIsNarrow(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  // 宽屏监听：跨过 lg 断点时切换是否可用多股同列
  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1024px)')
    const onChange = (event: MediaQueryListEvent) => setIsWide(event.matches)
    setIsWide(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  // 信号详情弹窗：Esc 关闭；桌面端视口变化时把浮窗夹回可见范围
  useEffect(() => {
    if (!detailSignal) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setDetailSignal(null)
    }
    const clampToViewport = () => {
      if (isNarrow) return
      const el = detailCardRef.current
      if (!el) return
      const maxX = Math.max(0, window.innerWidth - el.offsetWidth - 8)
      const maxY = Math.max(0, window.innerHeight - 48)
      setDetailPos((prev) => ({
        x: Math.min(Math.max(0, prev.x), maxX),
        y: Math.min(Math.max(0, prev.y), maxY),
      }))
    }
    clampToViewport()
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('resize', clampToViewport)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('resize', clampToViewport)
    }
  }, [detailSignal, isNarrow])

  // 多股同列点击信号：若详情浮窗当前位置挡住了目标格子，自动挪到不遮挡的角落；
  // 不挡时保持用户拖动后的位置（跨页定位等 DOM 更新完成后测量）
  useEffect(() => {
    if (!detailSignal || isNarrow || !gridActive) return
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (cancelled) return
      let target: Element | null = null
      try {
        target = document.querySelector(`[data-grid-symbol="${window.CSS.escape(detailSignal.symbol)}"]`)
      } catch {
        target = null
      }
      if (!target) return
      const r = target.getBoundingClientRect()
      const vw = window.innerWidth
      const vh = window.innerHeight
      const card = detailCardRef.current
      const cw = card?.offsetWidth || 320
      const ch = Math.min(card?.offsetHeight || 320, vh - 16)
      const gap = 8
      const overlapArea = (x: number, y: number) => {
        const ox = Math.max(0, Math.min(x + cw, r.right) - Math.max(x, r.left))
        const oy = Math.max(0, Math.min(y + ch, r.bottom) - Math.max(y, r.top))
        return ox * oy
      }
      setDetailPos((prev) => {
        if (overlapArea(prev.x, prev.y) === 0) return prev
        const maxX = Math.max(gap, vw - cw - gap)
        const maxY = Math.max(gap, vh - ch - gap)
        const candidates = [
          { x: gap, y: gap },
          { x: maxX, y: gap },
          { x: gap, y: maxY },
          { x: maxX, y: maxY },
        ]
        let best = candidates[0]
        let bestArea = Infinity
        for (const c of candidates) {
          const area = overlapArea(c.x, c.y)
          if (area < bestArea) {
            bestArea = area
            best = c
          }
        }
        if (bestArea > 0 || (best.x === prev.x && best.y === prev.y)) {
          // 四角都遮挡时选重叠最小处；仍有改善则采用
          return overlapArea(prev.x, prev.y) > bestArea ? best : prev
        }
        return best
      })
    }, 90)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [detailSignal, isNarrow, gridActive, gridCols, gridRows])

  const startDetailDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    if (isNarrow || e.button !== 0) return
    if ((e.target as HTMLElement).closest('button')) return
    detailDragRef.current = {
      startX: e.clientX,
      startY: e.clientY,
      originX: detailPos.x,
      originY: detailPos.y,
    }
    e.currentTarget.setPointerCapture(e.pointerId)
  }

  const moveDetailDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    const drag = detailDragRef.current
    if (!drag) return
    const el = detailCardRef.current
    const maxX = Math.max(0, window.innerWidth - (el?.offsetWidth ?? 320) - 8)
    const maxY = Math.max(0, window.innerHeight - 48)
    setDetailPos({
      x: Math.min(Math.max(0, drag.originX + e.clientX - drag.startX), maxX),
      y: Math.min(Math.max(0, drag.originY + e.clientY - drag.startY), maxY),
    })
  }

  const endDetailDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!detailDragRef.current) return
    detailDragRef.current = null
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
  }

  return (
    <div className="h-full flex flex-col">
      <header className="px-3 py-3 md:px-6 md:py-4 border-b border-border bg-surface/50">
        <div className="flex items-center gap-2 flex-wrap">
          <BellRing className="h-5 w-5 text-accent shrink-0" />
          <h1 className="text-base md:text-lg font-medium text-foreground">分时决策</h1>
          {status && (
            <span className="text-[11px] text-muted whitespace-nowrap hidden sm:inline">
              今日信号 {todaySignals.length} · 启用 {status.enabled_position_count}/{status.position_count}
              {status.last_fetch_error ? ' · 上轮失败' : ''}
            </span>
          )}
          <div className="ml-auto flex items-center gap-1.5 md:gap-2">
            {isWide && (
              <div className="relative flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => { setGridPickerOpen(false); setGridMode(false) }}
                  className={cn(
                    'h-7 px-2 rounded-btn border text-[11px] transition-colors',
                    !gridMode
                      ? 'bg-accent text-white border-accent'
                      : 'bg-elevated border-border text-secondary hover:text-foreground',
                  )}
                  title="单股详情（日K + 分时）"
                >
                  单股
                </button>
                <button
                  type="button"
                  onClick={() => setGridPickerOpen((v) => !v)}
                  className={cn(
                    'inline-flex items-center gap-1 h-7 px-2 rounded-btn border text-[11px] transition-colors',
                    gridMode
                      ? 'bg-accent text-white border-accent'
                      : 'bg-elevated border-border text-secondary hover:text-foreground',
                  )}
                  title="多股同列：点击选择显示的行列数"
                >
                  <LayoutGrid className="h-3.5 w-3.5" />
                  {gridMode ? `多股 ${gridRows}行×${gridCols}列${gridActivePreset ? ` · ${gridActivePreset.name}` : ''}` : '多股同列'}
                  <ChevronDown className="h-3 w-3" />
                </button>
                {gridPickerOpen && (
                  <>
                    <div
                      className="fixed inset-0 z-40"
                      onClick={() => { setGridPickerOpen(false); setGridHover(null) }}
                      aria-hidden="true"
                    />
                    <div className="absolute right-0 top-full mt-1 z-50 w-[232px] rounded-card border border-border bg-surface p-3 shadow-2xl">
                      {/* 类似同花顺「分时同列」的行列选择器：悬停预览，点击确定 列×行 */}
                      <div className="grid grid-cols-5 gap-1" onMouseLeave={() => setGridHover(null)}>
                        {Array.from({ length: 5 }).map((_, r) =>
                          Array.from({ length: 5 }).map((__, c) => {
                            const on = r < gridPreview.rows && c < gridPreview.cols
                            return (
                              <button
                                key={`${r}-${c}`}
                                type="button"
                                onMouseEnter={() => setGridHover({ rows: r + 1, cols: c + 1 })}
                                onClick={() => {
                                  setGridCols(c + 1)
                                  setGridRows(r + 1)
                                  setGridMode(true)
                                  setGridPickerOpen(false)
                                  setGridHover(null)
                                }}
                                className={cn(
                                  'h-5 w-full rounded-sm border transition-colors',
                                  on
                                    ? 'bg-accent/30 border-accent/60'
                                    : 'bg-elevated border-border/60 hover:bg-elevated/70',
                                )}
                                title={`${r + 1} 行 × ${c + 1} 列`}
                                aria-label={`${r + 1} 行 ${c + 1} 列`}
                              />
                            )
                          }),
                        )}
                      </div>
                      <div className="mt-2 text-center text-xs text-muted">
                        显示：
                        <span className="font-medium text-accent">
                          {gridPreview.rows}行 × {gridPreview.cols}列
                        </span>
                      </div>
                      <div className="mt-1 text-center text-[10px] text-muted">
                        点击选择显示的行列数（最多 5 行 × 5 列）
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          setGridMode(false)
                          setGridPickerOpen(false)
                          setGridHover(null)
                        }}
                        className="mt-2 w-full h-7 rounded-btn border border-border bg-elevated text-[11px] text-secondary hover:text-foreground"
                      >
                        切回单股详情
                      </button>
                    </div>
                  </>
                )}
              </div>
            )}
            <button
              type="button"
              disabled={!selectedSymbol}
              onClick={() => setReplayOpen(true)}
              className="h-7 px-2.5 rounded-btn border border-border bg-elevated text-[11px] text-secondary hover:text-foreground disabled:opacity-40 whitespace-nowrap"
              title={selectedSymbol ? `回测 ${selectedSymbol} 的两套 VWAP 策略` : '请先选择标的'}
            >
              分时回测
            </button>
            <button
              type="button"
              onClick={() => setCostOpen(true)}
              className="inline-flex items-center gap-1 h-7 px-2.5 rounded-btn border border-border bg-elevated text-[11px] text-secondary hover:text-foreground hover:bg-elevated/70"
              title="查看各市场做 T 成本并计算双边费用"
            >
              <Calculator className="h-3.5 w-3.5" /> 成本提示
            </button>
            {!mockSwitchHidden && (
              <div className="flex rounded-btn border border-border overflow-hidden text-[11px]" title="数据源视图">
                {(['real', 'mock'] as const).map((k) => (
                  <button
                    key={k}
                    type="button"
                    disabled={k === 'mock' && !frTestStatusQ.data?.mock_running}
                    className={`px-2 h-7 ${
                      activeSource === k
                        ? 'bg-accent text-white'
                        : 'bg-elevated text-secondary hover:text-foreground disabled:opacity-40'
                    }`}
                    onClick={() => switchDataSource(k)}
                  >
                    {k === 'real' ? '真实' : 'Mock'}
                  </button>
                ))}
              </div>
            )}
            <button
              type="button"
              onClick={() => setConfigOpen(true)}
              disabled={!config}
              className={cn(
                'inline-flex items-center gap-1 h-7 px-2.5 rounded-btn border text-[11px] transition-colors',
                configOpen
                  ? 'bg-accent text-white border-accent'
                  : 'bg-elevated border-border text-secondary hover:text-foreground hover:bg-elevated/70',
              )}
              title="信号配置：阈值与策略（保存/还原后自动收起）"
            >
              <Settings2 className="h-3.5 w-3.5" /> 信号配置
            </button>
          </div>
        </div>
        {activeSource === 'real' && config && riskStatus && <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs mt-2 text-secondary">
          <strong>{selectedSymbol || '全局'} · {(config.symbol_overrides[selectedSymbol]?.trade_mode ?? config.trade_mode) === 'day' ? '空仓日内' : '底仓做 T'}</strong>
          <span>占用 ¥{riskStatus.cash.toFixed(0)} / {config.risk.pool.toLocaleString()}</span>
          <span>{riskStatus.day} 已平 ¥{riskStatus.pnl.toFixed(2)} · 连亏 {riskStatus.streak} 笔 · 预留风险 ¥{riskStatus.reserved.toFixed(0)}</span>
          {riskStatus.reason && <strong role="alert" className="text-bear">{riskStatus.reason} · 暂停开仓</strong>}
          {riskStatus.blocks[selectedSymbol] && <span className="text-amber-500">最近拦截 · {riskStatus.blocks[selectedSymbol].reason}</span>}
          {reference && <span>IOPV {reference.value} · 折溢价 {reference.pct == null ? '待报价' : reference.pct.toFixed(2) + '%'} · {new Date(reference.ts_ms).toLocaleTimeString()}</span>}
          {selectedSymbol && <IopvInput key={selectedSymbol} symbol={selectedSymbol} />}
        </div>}
        {activeSource === 'real' && signalsQ.data?.cycle_error && <p role="alert">成交状态读取失败，已暂停闭环登记</p>}
        {activeSource === 'real' && <div className="max-h-[22vh] overflow-y-auto flex flex-wrap gap-3">
          {Object.entries(signalsQ.data?.cycles ?? {}).map(([symbol, c]) => c.active
            ? <CycleForm key={symbol + c.signal_ms} symbol={symbol} cycle={c} done={() => void signalsQ.refetch()} />
            : symbol === selectedSymbol && <p key={symbol} className="text-xs mt-2">{symbol} · {c.day} 最近整笔净额估算 {c.net?.toFixed(2)}（当地货币）</p>)}
        </div>}
      </header>

      <div className="flex-1 min-h-0 overflow-hidden px-3 py-3 md:px-6 md:py-4 flex flex-col gap-3 md:gap-4">
        {statusQ.isLoading || configQ.isLoading ? (
          <div className="text-sm text-muted py-8 text-center">加载中...</div>
        ) : !status || !config ? (
          <EmptyState icon={XCircle} title="加载失败" hint={statusQ.error?.message ?? configQ.error?.message ?? '未知错误'} />
        ) : (
          <>
            {/* 手机端列表/行情切换；桌面端双栏同时展示 */}
            <div className="lg:hidden flex rounded-btn border border-border bg-surface p-1 gap-1 shrink-0">
              <button
                type="button"
                onClick={() => setMobilePane('list')}
                className={cn(
                  'flex-1 h-8 rounded-btn text-xs font-medium transition-colors',
                  mobilePane === 'list' ? 'bg-accent text-white' : 'text-secondary hover:bg-elevated',
                )}
              >
                持仓 / 信号
              </button>
              <button
                type="button"
                onClick={() => setMobilePane('chart')}
                className={cn(
                  'flex-1 h-8 rounded-btn text-xs font-medium transition-colors truncate px-2',
                  mobilePane === 'chart' ? 'bg-accent text-white' : 'text-secondary hover:bg-elevated',
                )}
              >
                行情{selectedSymbol ? ` · ${positions.find((p) => p.symbol === selectedSymbol)?.name || selectedSymbol}` : ''}
              </button>
            </div>

            {/* 列表 + 详情：右侧整体复用 StockPanel（日K+分时）。
                左列 = 监控标的(上半) + 今日信号(下半)，各占一半高度、各自滚动；右列 = 详情占满剩余宽度 */}
            <div className="grid grid-cols-1 lg:grid-cols-[300px_1fr] gap-4 flex-1 min-h-0">
              {/* 左列容器 */}
              <div className={cn('flex-col gap-3 min-h-0', mobilePane === 'chart' ? 'hidden lg:flex' : 'flex')}>
                {/* 监控标的（上半）：最多展示 3 行，超出滚动，避免占半屏留白 */}
                <div className="bg-surface border border-border rounded-card flex flex-col overflow-hidden shrink-0">
                  <div className="flex items-center justify-between px-4 py-2 border-b border-border">
                    <h2 className="text-sm font-medium text-foreground">
                      监控标的 ({positions.length})
                    </h2>
                    <button
                      type="button"
                      onClick={() => setAddOpen(true)}
                      className="inline-flex items-center h-7 px-2 rounded-btn bg-accent text-[11px] text-white hover:bg-accent/90"
                    >
                      <Plus className="h-3 w-3 mr-0.5" /> 添加
                    </button>
                  </div>
                  {positions.length === 0 ? (
                    <EmptyState
                      icon={Bell}
                      title="监控列表为空"
                      hint="点击「添加」输入项目 symbol (300308.SZ / 00700.HK), 添加后启用即可开始日内监控。"
                    />
                  ) : (
                    <DndContext
                      sensors={positionSensors}
                      collisionDetection={closestCenter}
                      onDragEnd={handlePositionDragEnd}
                    >
                      <SortableContext
                        items={positions.map((p) => p.symbol)}
                        strategy={verticalListSortingStrategy}
                      >
                        <div className="overflow-y-auto max-h-[162px]">
                          {positions.map((p) => (
                            <PositionRow
                              key={p.symbol}
                              symbol={p.symbol}
                              name={p.name}
                              enabled={p.enabled}
                              active={p.symbol === selectedSymbol}
                              dataStatus={p.data_status}
                              hasOverride={Object.keys(config.symbol_overrides?.[p.symbol] ?? {}).length > 0}
                              pushMuted={config.symbol_overrides?.[p.symbol]?.auto_push_to_feishu === false}
                              onSelect={() => {
                                setSelectedSymbol(p.symbol)
                                setSignalFilter(p.symbol)
                                setMobilePane('chart')
                                setGridMode(false)
                              }}
                              onToggleEnabled={() => toggleEnabled.mutate({ symbol: p.symbol, enabled: !p.enabled })}
                              onOpenConfig={() => setConfigSymbol(p.symbol)}
                              onRemove={() => remove.mutate(p.symbol)}
                            />
                          ))}
                        </div>
                      </SortableContext>
                    </DndContext>
                  )}
                </div>

                {/* 今日信号（下半）：全部标的的触发记录，按时间倒序；点击行跳转该标的详情 */}
                <div className="bg-surface border border-border rounded-card flex flex-col overflow-hidden flex-1 min-h-0">
                  <div className="flex items-center justify-between px-4 py-2 border-b border-border text-xs flex-shrink-0">
                    <h2 className="text-sm font-medium text-foreground flex items-center gap-1.5">
                      <BellRing className="h-3.5 w-3.5 text-accent" />
                      今日信号 (
                      {signalFilter === 'all'
                        ? visibleTodaySignals.length
                        : `${filteredSignals.length}/${visibleTodaySignals.length}`}
                      )
                      {subjectUsSession && (
                        <span
                          className="inline-flex items-center rounded-full border border-border bg-elevated px-1.5 py-0.5 text-[10px] font-normal text-muted"
                          title="美股信号按当前分时图时段筛选；切换分时图顶部时段可查看其他时段"
                        >
                          美股 · {usSessionLabel}
                        </span>
                      )}
                    </h2>
                  </div>
                  {signalFilterOptions.length > 0 && (
                    <div className="px-3 py-1.5 border-b border-border flex flex-nowrap lg:flex-wrap gap-1 flex-shrink-0 overflow-x-auto">
                      <button
                        type="button"
                        onClick={() => setSignalFilter('all')}
                        className={`shrink-0 inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] transition-colors ${
                          signalFilter === 'all'
                            ? 'border-accent/50 bg-accent/15 text-accent'
                            : 'border-border bg-elevated text-secondary hover:text-foreground'
                        }`}
                      >
                        全部
                        <span className="font-mono opacity-70">{visibleTodaySignals.length}</span>
                      </button>
                      {signalFilterOptions.map((o) => {
                        const active = signalFilter === o.symbol
                        return (
                          <button
                            key={o.symbol}
                            type="button"
                            title={`${o.symbol} · 今日 ${o.count} 条信号`}
                            onClick={() => {
                              setSignalFilter(o.symbol)
                              setSelectedSymbol(o.symbol)
                            }}
                            className={`shrink-0 inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] transition-colors ${
                              active
                                ? 'border-accent/50 bg-accent/15 text-accent'
                                : 'border-border bg-elevated text-secondary hover:text-foreground'
                            }`}
                          >
                            {o.label}
                            <span className="font-mono opacity-70">{o.count}</span>
                          </button>
                        )
                      })}
                    </div>
                  )}
                  {selectedBudget && selectedBudget.cap > selectedBudget.used && (
                    <div className="px-3 py-1.5 border-b border-border text-[11px] text-muted">
                      {signalFilter === 'all' ? selectedSymbol : signalFilter} · 当前剩余 {selectedBudget.cap - selectedBudget.used} 条
                      {' · '}今日已用 {selectedBudget.used}/{selectedBudget.total}
                      {selectedBudget.next_at && ` · 当地 ${selectedBudget.next_at} 追加额度`}
                    </div>
                  )}
                  {budgetNotices.length > 0 && (
                    <div className="max-h-20 overflow-y-auto px-3 py-1.5 border-b border-border bg-warn/10 text-[11px] leading-relaxed text-warn flex-shrink-0">
                      {budgetNotices.join('；')}
                    </div>
                  )}
                  {/* 策略胜率 chips（近 5 天，+15 分钟方向命中；damped=已自动降权） */}
                  {(statsQ.data?.items ?? []).filter((st) => st.n > 0).length > 0 && (
                    <div className="px-4 py-1.5 border-b border-border flex flex-nowrap lg:flex-wrap gap-1.5 flex-shrink-0 overflow-x-auto">
                      {(statsQ.data?.items ?? [])
                        .filter((st: TSignalStatItem) => st.n > 0)
                        .slice(0, 6)
                        .map((st) => (
                          <span
                            key={`${st.symbol}-${st.kind}`}
                            title={`${st.symbol} · ${st.kind_label} · 近 5 天 ${st.n} 条有向信号 · 15 交易分钟平均方向收益（未扣费） ${st.avg_direction_r15 ?? '-'}%${st.damped ? ' · 已自动降权' : ''}`}
                            className={`shrink-0 inline-flex items-center gap-1 px-1.5 rounded text-[10px] ${
                              st.damped
                                ? 'bg-muted/40 text-muted line-through'
                                : (st.hit_rate ?? 0) >= 0.5
                                  ? 'bg-bull/10 text-bull'
                                  : 'bg-muted/30 text-secondary'
                            }`}
                          >
                            {st.kind_label}
                            <span className="font-mono">
                              {st.hit_rate != null ? `${Math.round(st.hit_rate * 100)}%` : '-'}
                            </span>
                            <span className="text-muted">({st.n})</span>
                          </span>
                        ))}
                    </div>
                  )}
                  <div className="flex-1 min-h-0 overflow-auto">
                    {filteredSignals.length === 0 ? (
                      <div className="px-3 py-4 text-xs text-muted">
                        {todaySignals.length === 0
                          ? '今日暂无信号'
                          : usSessionFiltering
                              && (signalFilter === 'all'
                                ? todaySignals
                                : todaySignals.filter((s) => s.symbol === signalFilter)
                              ).some((s) => usSessionOfTs(s.ts_ms) !== subjectUsSession)
                            ? `当前时段（${usSessionLabel}）暂无信号，可在分时图切换时段查看当日其他时段信号`
                            : '该标的今日暂无信号'}
                      </div>
                    ) : (
                      filteredSignals.map((s, i) => {
                        const t = new Date(s.ts_ms)
                        const hhmmss = `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}:${String(t.getSeconds()).padStart(2, '0')}`
                        const sideMeta = signalSideMeta(s.side)
                        // 策略名与上方「信号配置」勾选项同名（key 与后端 TSignal.kind 一致）
                        const strategyLabel =
                          STRATEGY_OPTIONS.find((o) => o.key === s.kind)?.label ?? s.kind
                        return (
                          <button
                            key={`${s.ts_ms}-${s.symbol}-${s.kind}-${i}`}
                            onClick={() => {
                              setSelectedSymbol(s.symbol)
                              setSignalFilter(s.symbol)
                              setMobilePane('chart')
                              // 每次点击都新建对象：重复点击同一条信号也能重新触发定位/高亮
                              setDetailSignal({ ...s })
                            }}
                            className={`w-full text-left px-3 py-2 border-b border-l-2 border-line/30 last:border-b-0 flex items-start gap-2 text-xs ${sideMeta.row}`}
                          >
                            <span
                              className={`flex-shrink-0 mt-0.5 w-5 h-5 grid place-items-center rounded border font-mono font-bold text-[11px] ${sideMeta.chip}`}
                            >
                              {sideMeta.mark}
                            </span>
                            <span className="min-w-0 flex-1">
                              <span className="flex items-center gap-1.5 min-w-0">
                                <span className="font-medium truncate">{s.name || s.symbol}</span>
                                <span className="ml-auto shrink-0 text-[11px] text-muted font-mono">{hhmmss}</span>
                              </span>
                              <span className="mt-0.5 flex items-center gap-1.5 flex-wrap">
                                <span className="font-mono font-semibold text-foreground">
                                  {formatSignalPrice(s.price)}
                                </span>
                                {s.price > 0 && (
                                  <span
                                    className={`font-mono text-[10px] ${
                                      s.change_pct >= 0 ? 'text-bull' : 'text-bear'
                                    }`}
                                  >
                                    {s.change_pct >= 0 ? '+' : ''}
                                    {s.change_pct.toFixed(2)}%
                                  </span>
                                )}
                                <span className="px-1 rounded bg-muted/40 text-muted text-[10px]">
                                  {strategyLabel}
                                </span>
                                {/* 买入/卖出 + 共振总分（聚合信号才有 score） */}
                                <span
                                  className={`inline-flex items-center gap-1 px-1.5 py-px rounded border font-medium text-[10px] ${sideMeta.chip}`}
                                  title={s.kinds?.length ? `共振策略: ${s.kinds.join(', ')}` : '共振总分'}
                                >
                                  <span>{sideMeta.label}{s.phase === 'exit' ? '平仓' : s.phase === 'open' ? '开仓' : ''}</span>
                                  {typeof s.score === 'number' && s.score > 0 && (
                                    <span className="font-mono">{Math.round(s.score)}分</span>
                                  )}
                                </span>
                              </span>
                              <span className="mt-0.5 block text-muted truncate" title={s.detail}>
                                {s.detail}
                              </span>
                            </span>
                          </button>
                        )
                      })
                    )}
                  </div>
                </div>
              </div>

              {/* 单票详情：直接复用 StockPanel（日K+分时）。
                  intradayKind 走 free_realtime 模块的 /api/free-realtime/intraday（real/mock 视图跟随页头切换），
                  而不是 /api/kline/minute（后者会回退 TickFlow 免费服务，但免费服务不支持分钟K，会失败）。 */}
              {/* 右列：顶部韩国KOSPI 参考条 + 下方主图（单股详情 / 多股同列 / 空态） */}
              <div className={cn(
                'min-w-0 min-h-0 flex-col gap-2 overflow-hidden',
                mobilePane === 'list' ? 'hidden lg:flex' : 'flex',
              )}>
                <KospiStrip />
                {gridActive ? (
                  <div className="min-w-0 min-h-0 flex-1 flex flex-col overflow-hidden">
                    <MultiStockGrid
                      layout={{ cols: gridCols, rows: gridRows }}
                      items={gridItems}
                      pinned={gridPinnedActive}
                      onTogglePin={handleToggleGridPin}
                      onResetOrder={handleResetGridOrder}
                      onSwap={handleSwapGrid}
                      onOpenSingle={(sym) => {
                        setSelectedSymbol(sym)
                        setSignalFilter(sym)
                        setGridMode(false)
                      }}
                      intradayKind={activeSource}
                      refetchIntervalMs={intradayRefetchMs}
                      activeSignal={detailSignal}
                      presets={gridPresets}
                      activePresetId={gridActivePresetId}
                      activePresetDirty={gridActivePresetDirty}
                      onApplyPreset={handleApplyGridPreset}
                      onSavePreset={handleSaveGridPreset}
                      onDeletePreset={handleDeleteGridPreset}
                      resetPageKey={gridResetPageKey}
                    />
                  </div>
                ) : selectedSymbol ? (
                  <div className="min-w-0 min-h-0 flex-1 flex flex-col gap-2 overflow-hidden">
                  <div className="flex items-start gap-2 shrink-0">
                    <div className="flex-1 min-w-0">
                      <DailyRegimeBanner
                        data={dailyRegimeQ.data}
                        loading={dailyRegimeQ.isLoading}
                        error={dailyRegimeQ.isError}
                      />
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={showDailyK}
                      onClick={() => {
                        setShowDailyK((v) => {
                          const next = !v
                          try {
                            localStorage.setItem('positionT.showDailyK', next ? '1' : '0')
                          } catch {
                            // ignore
                          }
                          return next
                        })
                      }}
                      className="shrink-0 inline-flex items-center gap-1.5 rounded-btn border border-border bg-surface px-2 py-1 text-[11px] text-secondary hover:text-foreground hover:bg-elevated transition-colors"
                      title={showDailyK
                        ? '当前：左日K + 右分时（点击切换为仅分时图）'
                        : '当前：仅分时图（点击恢复左日K + 右分时）'}
                    >
                      <span>显示日K</span>
                      <span
                        className={`relative inline-flex h-3.5 w-6 items-center rounded-full transition-colors ${
                          showDailyK ? 'bg-accent' : 'bg-border'
                        }`}
                      >
                        <span
                          className={`absolute h-2.5 w-2.5 rounded-full bg-white transition-all ${
                            showDailyK ? 'left-[13px]' : 'left-[2px]'
                          }`}
                        />
                      </span>
                    </button>
                  </div>
                  <div className="min-w-0 min-h-0 flex-1 flex flex-col overflow-y-auto">
                    <StockPanel
                      // key=标的: 切换标的时整体重挂载。StockPanel 内部用
                      // onDataChange(子 effect) + symbol变化重置(父 effect) 组合,
                      // 而 React 子 effect 先于父 effect 执行 —— 切回已缓存标的时
                      // 父的重置会抹掉子刚上报的数据且子不再重报, 分时面板因此
                      // 消失 (需手动刷新)。重挂载走「首次挂载跳过重置」的路径, 彻底规避。
                      key={selectedSymbol}
                      symbol={selectedSymbol}
                      showIntraday
                      intradayOnly={!showDailyK}
                      intradayKind={activeSource}
                      height={isNarrow ? 360 : 560}
                      autoHeight
                      className="min-w-0 min-h-[420px] flex-1"
                      refetchIntervalMs={intradayRefetchMs}
                      tradeMarks={tradeMarks}
                    />
                  </div>
                  </div>
                ) : (
                  <EmptyState
                    icon={BellRing}
                    title="点击左侧标的查看详情"
                    hint="选中后右侧会展示日K + 分时图（数据源未提供时用模拟数据预览 UI）。"
                  />
                )}
              </div>
            </div>
          </>
        )}
      </div>

      {/* 今日信号详情：列表里 detail 一行截断，点击后完整展示判定依据。
          固定在左侧，不遮挡右侧分时图（当前信号会在分时图上用紫色高亮）。 */}
      {detailSignal && (
        <>
          {isNarrow && (
            <div
              className="fixed inset-0 z-40 bg-black/50"
              onClick={() => setDetailSignal(null)}
              aria-hidden="true"
            />
          )}
          <div
            ref={detailCardRef}
            style={isNarrow ? undefined : { left: detailPos.x, top: detailPos.y }}
            className={isNarrow
              ? 'fixed inset-x-0 bottom-0 z-50 max-h-[85vh] overflow-y-auto rounded-t-2xl border-t border-border bg-surface p-4 pb-[calc(1rem+env(safe-area-inset-bottom))] shadow-2xl'
              : 'fixed z-50 w-[320px] max-w-[calc(100vw-16px)] max-h-[calc(100vh-16px)] overflow-y-auto bg-surface border border-border rounded-card p-4 shadow-2xl'}
            aria-label="信号详情"
            role="dialog"
            aria-modal={isNarrow || undefined}
          >
            {isNarrow && <div className="mx-auto -mt-1 mb-2 h-1 w-10 rounded-full bg-border" />}
            <div
              className={isNarrow
                ? 'flex items-center justify-between mb-3'
                : 'flex items-center justify-between mb-3 cursor-grab active:cursor-grabbing select-none touch-none'}
              onPointerDown={isNarrow ? undefined : startDetailDrag}
              onPointerMove={isNarrow ? undefined : moveDetailDrag}
              onPointerUp={isNarrow ? undefined : endDetailDrag}
              onPointerCancel={isNarrow ? undefined : endDetailDrag}
              title={isNarrow ? undefined : '按住拖动卡片'}
            >
              <h3 className="text-sm font-medium text-foreground flex items-center gap-2">
                {!isNarrow && <GripHorizontal className="h-4 w-4 text-muted shrink-0" />}
                <BellRing className="h-4 w-4 text-accent" /> 信号详情
                <span className="inline-flex items-center gap-1 text-[10px] font-normal text-muted">
                  <span className="inline-block w-2 h-2 rounded-full bg-[#8B5CF6]" />
                  {gridActive && detailSignal && !gridItems.some((it) => it.symbol === detailSignal.symbol)
                    ? '该股不在多股同列中'
                    : '分时图已标出'}
                </span>
              </h3>
              <button
                type="button"
                onClick={() => setDetailSignal(null)}
                className="h-7 w-7 grid place-items-center rounded-btn text-muted hover:bg-elevated hover:text-foreground"
                aria-label="关闭"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="space-y-3 text-xs">
              <div className="flex items-center gap-2">
                {detailSideMeta && (
                  <span
                    className={`px-1.5 py-0.5 rounded border font-bold text-[11px] ${detailSideMeta.chip}`}
                  >
                    {detailSideMeta.mark} {detailSideMeta.label}
                  </span>
                )}
                <span className="font-medium text-foreground">
                  {detailSignal.name || detailSignal.symbol}
                </span>
                <span className="font-mono text-muted">{detailSignal.symbol}</span>
              </div>

              <div className="grid grid-cols-2 gap-y-2 rounded-btn bg-elevated/40 p-3">
                <div>
                  <span className="text-muted mr-2">时间</span>
                  <span className="font-mono">
                    {new Date(detailSignal.ts_ms).toLocaleString('zh-CN', { hour12: false })}
                  </span>
                </div>
                <div>
                  <span className="text-muted mr-2">共振分</span>
                  <span className="font-mono">
                    {typeof detailSignal.score === 'number' ? detailSignal.score.toFixed(0) : '-'}
                  </span>
                </div>
                <div>
                  <span className="text-muted mr-2">触发价</span>
                  <span className="font-mono">{detailSignal.price.toFixed(3)}</span>
                </div>
                <div>
                  <span className="text-muted mr-2">涨跌幅</span>
                  <span className="font-mono">
                    {detailSignal.change_pct > 0 ? '+' : ''}
                    {detailSignal.change_pct.toFixed(2)}%
                  </span>
                </div>
                <div>
                  <span className="text-muted mr-2">昨收</span>
                  <span className="font-mono">{detailSignal.prev_close.toFixed(3)}</span>
                </div>
                <div>
                  <span className="text-muted mr-2">级别 / 来源</span>
                  <span>
                    {detailSignal.severity === 'high' ? '高' : '中'} ·{' '}
                    {detailSignal.source === 'mock' ? '模拟' : '真实'}
                  </span>
                </div>
              </div>

              <div>
                <div className="text-muted mb-1">命中策略</div>
                <div className="flex flex-wrap gap-1">
                  {(detailSignal.kinds?.length ? detailSignal.kinds : [detailSignal.kind]).map(
                    (kind) => (
                      <span
                        key={kind}
                        className="px-1.5 py-0.5 rounded bg-accent/10 text-accent text-[11px]"
                      >
                        {STRATEGY_OPTIONS.find((o) => o.key === kind)?.label ?? kind}
                      </span>
                    ),
                  )}
                </div>
              </div>

              <div>
                <div className="text-muted mb-1">判定依据</div>
                <div className="whitespace-pre-wrap rounded-btn border border-border bg-elevated/30 p-3 leading-relaxed text-foreground">
                  {detailSignal.detail || '无'}
                </div>
              </div>

              {activeSource === 'real' && detailSignal.source === 'real' && detailSignal.phase === 'open'
                && config?.managed_vwap && signalsQ.data?.cycles && !signalsQ.data.cycle_error
                && !signalsQ.data.cycles[detailSignal.symbol]?.active &&
                <CycleForm key={detailSignal.symbol + detailSignal.ts_ms} symbol={detailSignal.symbol}
                  signal={detailSignal} cycle={signalsQ.data.cycles[detailSignal.symbol]}
                  done={() => { setDetailSignal(null); void signalsQ.refetch() }} />}
              {detailSignal.daily_hint && (
                <div>
                  <div className="text-muted mb-1">日线定调</div>
                  <div className="rounded-btn border border-border bg-elevated/30 p-3 leading-relaxed text-foreground">
                    {detailSignal.daily_hint}
                  </div>
                </div>
              )}
            </div>

            <div className="mt-4 flex justify-end">
              <button
                type="button"
                onClick={() => setDetailSignal(null)}
                className="h-8 px-3 rounded-btn border border-border bg-elevated text-xs text-foreground hover:bg-elevated/70"
              >
                关闭
              </button>
            </div>
          </div>
        </>
      )}

      {config && configSymbol && (
        <SymbolConfigDialog
          key={configSymbol}
          symbol={configSymbol}
          name={positions.find((p) => p.symbol === configSymbol)?.name ?? ''}
          config={config}
          onClose={() => setConfigSymbol(null)}
        />
      )}

      <AddPositionDialog open={addOpen} onClose={() => setAddOpen(false)} />
      {replayOpen && selectedSymbol && (
        <ReplayDialog key={selectedSymbol} config={config} symbol={selectedSymbol} onClose={() => setReplayOpen(false)} />
      )}
      {costOpen && <CostHintDialog onClose={() => setCostOpen(false)} />}

      {/* 信号配置弹层：内容与原先折叠面板一致；保存/还原后自动收起 */}
      {configOpen && config && (
        <div
          className="fixed inset-0 z-[70] flex items-center justify-center p-4 bg-black/50"
          onClick={() => setConfigOpen(false)}
        >
          <div
            className="w-full max-w-2xl max-h-[85vh] flex flex-col rounded-card border border-border bg-surface shadow-2xl overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center gap-2 px-4 py-3 border-b border-border shrink-0">
              <Settings2 className="h-4 w-4 text-accent" />
              <h2 className="text-sm font-medium text-foreground">信号配置</h2>
              <button
                type="button"
                onClick={() => setConfigOpen(false)}
                className="ml-auto inline-flex items-center justify-center h-7 w-7 rounded-btn text-muted hover:text-foreground hover:bg-elevated"
                title="关闭"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="overflow-y-auto">
              <ConfigCard config={config} onDone={() => setConfigOpen(false)} />
            </div>
          </div>
        </div>
      )}
    </div>
  )
}