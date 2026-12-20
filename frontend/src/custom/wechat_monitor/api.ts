// 公众号监控 API 封装 — 复用项目统一 api 入口
import { api } from '@/lib/api'

export const wechatMonitorApi = {
  sources: api.wechatMonitorSources,
  addSource: (link: string) => api.wechatMonitorAddSource(link),
  deleteSource: (feedId: string) => api.wechatMonitorDeleteSource(feedId),
  status: api.wechatMonitorStatus,
  check: (useAi?: boolean) => api.wechatMonitorCheck(useAi),
  baseline: api.wechatMonitorBaseline,
  testPush: api.wechatMonitorTestPush,
}

export type WechatMonitorStatus = Awaited<ReturnType<typeof api.wechatMonitorStatus>>
export type WechatMonitorSource = Awaited<ReturnType<typeof api.wechatMonitorSources>>['items'][number]

// 共享样式（与项目其他页面同口径）
export const BTN_PRIMARY =
  'inline-flex items-center gap-1 h-8 px-3 rounded-btn bg-accent text-xs text-white hover:bg-accent/90 disabled:opacity-50'
export const BTN_SECONDARY =
  'inline-flex items-center gap-1 h-8 px-3 rounded-btn bg-elevated text-xs text-secondary hover:text-foreground disabled:opacity-50'
export const INPUT_CLS =
  'mt-1 w-full bg-elevated border border-border rounded-btn px-2 py-1.5 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-accent'
