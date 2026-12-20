import { useState, type ReactNode } from 'react'
import { cn } from '@/lib/cn'

/** 统计卡片: 标签 + 等宽数值 + 口径提示。 */
export function StatCard({
  label,
  value,
  hint,
  tone = 'default',
}: {
  label: string
  value: ReactNode
  hint?: string
  tone?: 'default' | 'up' | 'down'
}) {
  return (
    <div className="rounded-card border border-border bg-surface px-3 py-2.5">
      <div className="text-[11px] text-muted">{label}</div>
      <div
        className={cn(
          'num mt-1 text-lg font-semibold',
          tone === 'up' && 'text-bull',
          tone === 'down' && 'text-bear',
        )}
      >
        {value}
      </div>
      {hint && <div className="mt-0.5 text-[11px] text-muted">{hint}</div>}
    </div>
  )
}

/** 名次徽标: 前三名给颜色, 其余保持安静。 */
export function RankBadge({ rank }: { rank: number }) {
  const tone =
    rank === 1
      ? 'bg-warning/15 text-warning'
      : rank === 2
        ? 'bg-accent/15 text-accent'
        : rank === 3
          ? 'bg-elevated text-foreground'
          : 'text-muted'
  return (
    <span
      className={cn(
        'num inline-flex h-5 min-w-5 items-center justify-center rounded px-1 text-[11px]',
        tone,
      )}
    >
      {rank}
    </span>
  )
}

/** 上榜点阵: 每格代表一个榜单, 亮起即上榜。 */
export function Dots({ count, total }: { count: number; total: number }) {
  return (
    <span className="inline-flex items-center gap-0.5 align-middle">
      {Array.from({ length: total }, (_, i) => (
        <i
          key={i}
          className={cn('h-1.5 w-1.5 rounded-full', i < count ? 'bg-accent' : 'bg-border')}
        />
      ))}
    </span>
  )
}

/** 强度条: 按数值相对全池最大值归一化, 仅用于视觉比较。 */
export function ScoreBar({ value }: { value: number }) {
  const width = Math.max(3, Math.min(100, value))
  return (
    <span className="inline-block h-1.5 w-16 overflow-hidden rounded-full bg-border/60 align-middle">
      <i className="block h-full rounded-full bg-accent" style={{ width: `${width}%` }} />
    </span>
  )
}

export function Tag({
  children,
  tone = 'default',
}: {
  children: ReactNode
  tone?: 'default' | 'up' | 'down' | 'hot'
}) {
  return (
    <span
      className={cn(
        'inline-flex items-center rounded px-1.5 py-0.5 text-[11px]',
        tone === 'up' && 'bg-bull/10 text-bull',
        tone === 'down' && 'bg-bear/10 text-bear',
        tone === 'hot' && 'bg-warning/10 text-warning',
        tone === 'default' && 'bg-elevated text-secondary',
      )}
    >
      {children}
    </span>
  )
}

// ── 悬停提示 ──────────────────────────────────────────────────────────
// 表格在滚动容器里, 用 fixed 层 + 视口坐标, 避免被 overflow 裁掉。

export interface TipState {
  x: number
  y: number
  content: ReactNode
}

export function useTip() {
  const [tip, setTip] = useState<TipState | null>(null)
  return {
    tip,
    show: (content: ReactNode, e: { clientX: number; clientY: number }) =>
      setTip({ x: e.clientX, y: e.clientY, content }),
    move: (e: { clientX: number; clientY: number }) =>
      setTip(prev => (prev ? { ...prev, x: e.clientX, y: e.clientY } : null)),
    hide: () => setTip(null),
  }
}

export function TipLayer({ tip }: { tip: TipState | null }) {
  if (!tip) return null
  const width = 288
  const left = Math.max(8, Math.min(tip.x + 16, window.innerWidth - width - 8))
  const top = Math.max(8, Math.min(tip.y + 18, window.innerHeight - 220))
  return (
    <div
      style={{ left, top, width }}
      className="pointer-events-none fixed z-50 rounded-card border border-border bg-surface p-2.5 text-[11px] leading-relaxed text-secondary shadow-xl"
    >
      {tip.content}
    </div>
  )
}
