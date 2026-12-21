// 免费实时行情共享轮询 hooks — 统一 status query key 与轮询节奏
import { useQuery } from '@tanstack/react-query'
import { usePreferences } from '@/lib/useSharedQueries'
import { freeRealtimeApi } from './api'

export const FR_STATUS_KEY = ['free-realtime', 'status'] as const
export const FR_TEST_STATUS_KEY = ['free-realtime-test', 'status'] as const
/** 工具测试页（设置 → 菜单里的隐藏项 ID 即路由路径） */
export const TOOL_TEST_NAV_PATH = '/free-realtime-test'

/** 「工具测试」菜单被隐藏时返回 true：业务模块应固定使用真实行情、不展示 真实/Mock 切换按钮。 */
export function useMockSwitchHidden(): boolean {
  const { data: prefs } = usePreferences()
  return (prefs?.nav_hidden ?? []).includes(TOOL_TEST_NAV_PATH)
}

/** 免费实时行情调度器状态（运行时 5s / 停止时 15s 轮询） */
export function useFreeRealtimeSchedulerStatus(enabled = true) {
  return useQuery({
    queryKey: FR_STATUS_KEY,
    queryFn: freeRealtimeApi.status,
    enabled,
    refetchInterval: (q) => (q.state.data?.running ? 5000 : 15000),
  })
}

/** 测试页 mock/真实循环状态（任一运行 3s 高频 / 停止 15s 低频仅用于感知启动） */
export function useFreeRealtimeTestStatus(enabled = true) {
  return useQuery({
    queryKey: FR_TEST_STATUS_KEY,
    queryFn: freeRealtimeApi.testStatus,
    enabled,
    refetchInterval: (q) => {
      const d = q.state.data
      return d && (d.mock_running || d.real_loop_running) ? 3000 : 15000
    },
  })
}

/** 分时图轮询节奏：调度器或测试页循环运行时轮询（读取本地内存/parquet, 开销可忽略）。
 *
 *  抓取间隔可能配得较长（如 30s, 对外限流友好）, 但分时轮询封顶 5s ——
 *  否则行情间隔一长, 图表长时间不动, 看起来像"卡住, 刷新页面才有变化"。
 *  空闲（无任何循环运行）时 15s 兜底轮询: 数据源启动后无需刷新页面即可恢复渲染
 *  (状态 query 也会在 5-15s 内感知启动并切回快节奏)。
 */
export function useFreeRealtimeIntradayRefetchMs(enabled = true): number | false {
  const statusQ = useFreeRealtimeSchedulerStatus(enabled)
  const testQ = useFreeRealtimeTestStatus(enabled)
  const frTestRunning = !!(testQ.data?.mock_running || testQ.data?.real_loop_running)
  if (statusQ.data?.running || frTestRunning) {
    const fetchMs = Math.max(1000, (statusQ.data?.interval_sec ?? 3) * 1000)
    return Math.min(5000, fetchMs)
  }
  return 15_000
}
