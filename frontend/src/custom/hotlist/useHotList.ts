import { useCallback, useEffect, useState } from 'react'
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, type HotListSnapshot } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

/** 页面轮询间隔: 与后端缓存 TTL 对齐, 避免无意义地打源站。 */
export const REFRESH_MS = 5 * 60 * 1000

export type HotListMode = 'live' | 'mock'

function pad(value: number): string {
  return String(value).padStart(2, '0')
}

/**
 * 人气榜快照 + 5 分钟自动轮询。
 *
 * 自动/手动刷新都走 `force=true`: 明确要最新数据, 由后端决定是否复用上一份成功结果。
 * 刷新期间保留上一份快照(keepPreviousData), 列表不会闪成空。
 */
export function useHotList(mode: HotListMode = 'live') {
  const queryClient = useQueryClient()
  const [auto, setAuto] = useState(true)
  const [nextAt, setNextAt] = useState(() => Date.now() + REFRESH_MS)
  const [countdown, setCountdown] = useState('05:00')

  const query = useQuery({
    queryKey: QK.hotListSnapshot(mode),
    queryFn: () => api.hotListSnapshot(mode),
    staleTime: 60_000,
    placeholderData: keepPreviousData,
  })

  const force = useMutation({
    mutationFn: () => api.hotListSnapshot(mode, true),
    onSuccess: (data: HotListSnapshot) => {
      queryClient.setQueryData(QK.hotListSnapshot(mode), data)
      setNextAt(Date.now() + REFRESH_MS)
    },
  })
  const { mutate } = force

  const refresh = useCallback(() => mutate(), [mutate])

  const toggleAuto = useCallback(() => {
    setAuto(prev => {
      const next = !prev
      if (next) setNextAt(Date.now() + REFRESH_MS)
      return next
    })
  }, [])

  useEffect(() => {
    if (!auto) {
      setCountdown('已暂停')
      return
    }
    const timer = setInterval(() => {
      const left = nextAt - Date.now()
      if (left <= 0) {
        setNextAt(Date.now() + REFRESH_MS)
        mutate()
        return
      }
      setCountdown(`${pad(Math.floor(left / 60000))}:${pad(Math.floor((left % 60000) / 1000))}`)
    }, 1000)
    return () => clearInterval(timer)
  }, [auto, nextAt, mutate])

  return {
    data: query.data,
    isLoading: query.isLoading,
    isFetching: query.isFetching || force.isPending,
    error: (query.error ?? force.error) as Error | null,
    auto,
    toggleAuto,
    countdown,
    refresh,
  }
}
