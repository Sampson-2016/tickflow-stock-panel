// 免费实时行情测试页 - mock 循环 + 真实循环 + 一键清空
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Pause,
  Play,
  RefreshCcw,
  Send,
  Sparkles,
  Trash2,
} from 'lucide-react'
import { useEffect, useState } from 'react'
import { toast } from '@/components/Toast'
import {
  ACCELERATIONS,
  BTN_GHOST,
  BTN_PRIMARY,
  BTN_SECONDARY,
  BTN_SM_PRIMARY,
  BTN_SM_SECONDARY,
  freeRealtimeApi,
  type FreeRealtimeTestStatus,
} from './api'
import { FR_TEST_STATUS_KEY, useFreeRealtimeTestStatus } from './hooks'
import { StockIntradayChart } from '@/components/StockIntradayChart'

const QK = ['free-realtime-test'] as const
const collectKey = () => [...QK, 'collect-symbols'] as const
// mock 虚拟时钟起点白名单（与后端 _ALLOWED_START_TIMES 一致）
const START_TIMES = [
  '08:00', '09:00', '09:15', '09:30', '10:30', '11:00', '13:00', '14:00',
  '16:00', '17:00', '21:30', '22:30',
] as const

function usIsDst(replayDate?: string): boolean {
  const d = replayDate ? new Date(`${replayDate}T12:00:00Z`) : new Date()
  const name = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York',
    timeZoneName: 'shortOffset',
  }).formatToParts(d).find((p) => p.type === 'timeZoneName')?.value ?? 'GMT-5'
  const m = name.match(/GMT([+-])(\d+)/)
  return !!m && m[1] === '-' && Number(m[2]) <= 4
}

/** 指定日期(默认今天)美股常规开盘对应的北京时间（自动处理夏令时/冬令时） */
function usOpenBeijing(replayDate?: string): string {
  return usIsDst(replayDate) ? '21:30' : '22:30'
}

/** 美股盘前全时段起点（美东 04:00，交易日 24h 回放起点）对应的北京时间 */
function usPreBeijing(replayDate?: string): string {
  return usIsDst(replayDate) ? '16:00' : '17:00'
}

/** 美股夜盘起点（美东 20:00）对应的北京时间（夏令时/冬令时下个自然日早晨） */
function usNightBeijing(replayDate?: string): string {
  return usIsDst(replayDate) ? '08:00' : '09:00'
}

export function FreeRealtimeTestPage() {
  const qc = useQueryClient()
  // 运行时 3s 高频；停止时 15s 低频仅用于感知用户何时启动循环（与其他页面统一口径）
  const statusQ = useFreeRealtimeTestStatus()
  // 后端 mock 配置（加速倍率/起点时间），用于把本地 state 与后端对齐
  const mockConfigQ = useQuery({
    queryKey: [...QK, 'mock-config'] as const,
    queryFn: freeRealtimeApi.testMockConfig,
  })
  // 当前 mock/真实循环会拉的标的（来自三个模块 collector）
  // 仅在运行时轮询；停止时不轮询，避免无谓请求
  const collectQ = useQuery({
    queryKey: collectKey(),
    queryFn: freeRealtimeApi.testCollectSymbols,
    refetchInterval: () => {
      const s = statusQ.data
      return s && (s.mock_running || s.real_loop_running) ? 5000 : false
    },
  })
  // 群推送是否附带 MA 计算详情（与配置页共享 queryKey）
  const configQ = useQuery({
    queryKey: ['free-realtime', 'config'] as const,
    queryFn: freeRealtimeApi.getConfig,
  })
  const pushMaDetail = !!configQ.data?.push_ma_detail
  const pushMaDetailMut = useMutation({
    mutationFn: (next: boolean) => freeRealtimeApi.putConfig({ push_ma_detail: next }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['free-realtime', 'config'] as const })
      toast('推送设置已更新', 'success')
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const [acceleration, setAcceleration] = useState<number>(1)
  const [startTime, setStartTime] = useState<string>('09:15')
  const [mode, setMode] = useState<'random' | 'real'>('random')
  const [replayDate, setReplayDate] = useState<string>('')
  const [previewSymbol, setPreviewSymbol] = useState('')

  // 后端 mock 配置到达时同步本地 state（acceleration/startTime 不再是硬编码默认值）
  useEffect(() => {
    const cfg = mockConfigQ.data?.config
    if (!cfg) return
    if (typeof cfg.acceleration === 'number') setAcceleration(cfg.acceleration)
    if (typeof cfg.start_time === 'string') setStartTime(cfg.start_time)
    if (cfg.mode === 'real' || cfg.mode === 'random') setMode(cfg.mode)
    if (typeof cfg.replay_date === 'string') setReplayDate(cfg.replay_date)
  }, [mockConfigQ.data])

  // 真实分时回放: 拉取预览标的最近可回放的交易日列表（约最近 30 个交易日）
  const replayDaysQ = useQuery({
    queryKey: [...QK, 'replay-days', previewSymbol] as const,
    queryFn: () => freeRealtimeApi.testReplayDays(previewSymbol),
    enabled: mode === 'real' && !!previewSymbol,
    staleTime: 10 * 60 * 1000,
  })
  // 首次拿到可用日期列表时, 若尚未选择日期则默认最近交易日
  useEffect(() => {
    if (mode === 'real' && !replayDate && replayDaysQ.data?.dates.length) {
      setReplayDate(replayDaysQ.data.dates[0])
    }
  }, [mode, replayDate, replayDaysQ.data])

  // StockIntradayChart 的 tick 路径需要 date 才会激活；测试页传「今天」即可
  const todayStr = (() => {
    const d = new Date()
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
  })()

  // 首次拿到 collect 结果，自动填预览标的（方便用户立刻看到图）
  if (collectQ.data && !previewSymbol && collectQ.data.symbols.length > 0) {
    setPreviewSymbol(collectQ.data.symbols[0])
  }

  const putMock = useMutation({
    mutationFn: (patch: Record<string, unknown>) =>
      freeRealtimeApi.testMockPutConfig(patch),
    onSuccess: () => toast('加速倍率已保存', 'success'),
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const startMock = useMutation({
    mutationFn: freeRealtimeApi.testMockStart,
    onSuccess: () => qc.invalidateQueries({ queryKey: FR_TEST_STATUS_KEY }),
  })
  const stopMock = useMutation({
    mutationFn: freeRealtimeApi.testMockStop,
    onSuccess: () => qc.invalidateQueries({ queryKey: FR_TEST_STATUS_KEY }),
  })
  const startReal = useMutation({
    mutationFn: freeRealtimeApi.testRealStart,
    onSuccess: () => qc.invalidateQueries({ queryKey: FR_TEST_STATUS_KEY }),
  })
  const stopReal = useMutation({
    mutationFn: freeRealtimeApi.testRealStop,
    onSuccess: () => qc.invalidateQueries({ queryKey: FR_TEST_STATUS_KEY }),
  })
  function invalidateMockDerivedQueries() {
    // 刷新状态（tick_count/last_tick_ms 归零）+ 分时预览（曲线清空）
    // 不能只 invalidate 测试页 status，分时图用的是 StockIntradayChart 的独立 query
    // （['free-realtime', 'intraday', symbol, kind]），必须用前缀匹配清掉所有 intraday 缓存
    qc.invalidateQueries({ queryKey: FR_TEST_STATUS_KEY })
    qc.invalidateQueries({ queryKey: ['free-realtime', 'intraday'] })
    qc.invalidateQueries({ queryKey: ['t-signal', 'signals'] })
    qc.invalidateQueries({ queryKey: ['t-signal', 'stats'] })
    qc.invalidateQueries({ queryKey: ['free-realtime-overbought', 'signals'] })
  }
  const clearMut = useMutation({
    mutationFn: (kind: 'real' | 'mock') => freeRealtimeApi.testClear(kind),
    onSuccess: (r) => {
      toast(`已清空 ${r.kind} 落盘 (${r.removed} 项)`, 'success')
      if (r.kind === 'mock') {
        invalidateMockDerivedQueries()
      } else {
        qc.invalidateQueries({ queryKey: FR_TEST_STATUS_KEY })
        qc.invalidateQueries({ queryKey: ['free-realtime', 'intraday'] })
      }
    },
  })
  const resetReplayMut = useMutation({
    mutationFn: freeRealtimeApi.testMockReset,
    onSuccess: (r) => {
      toast(`已重置回放状态 (清理 ${r.removed} 项)，分钟线缓存已保留`, 'success')
      invalidateMockDerivedQueries()
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const wechatRawMut = useMutation({
    mutationFn: () => freeRealtimeApi.testWechatSend(false),
    onSuccess: (r) => {
      if (r.pushed > 0) toast(`原文直发成功，推送 ${r.pushed} 篇`, 'success')
      else toast(`无新文章（本轮检查 ${r.checked} 篇）`, 'success')
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const wechatAiMut = useMutation({
    mutationFn: () => freeRealtimeApi.testWechatSend(true),
    onSuccess: (r) => {
      if (r.pushed > 0) toast(`AI 总结推送成功，推送 ${r.pushed} 篇`, 'success')
      else toast(`无新文章（本轮检查 ${r.checked} 篇）`, 'success')
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })

  function changeAcceleration(a: number) {
    setAcceleration(a)
    putMock.mutate({ acceleration: a })
  }
  function changeStartTime(t: string) {
    setStartTime(t)
    putMock.mutate({ start_time: t })
  }
  function changeMode(m: 'random' | 'real') {
    setMode(m)
    putMock.mutate({ mode: m })
  }
  function changeReplayDate(d: string) {
    setReplayDate(d)
    putMock.mutate({ replay_date: d })
  }

  // 回放模式下 tick 时间戳落在回放日, 分时图查询日期跟随; 随机模式用今天
  const chartDate =
    mode === 'real' && replayDate ? replayDate : todayStr

  const status: FreeRealtimeTestStatus | undefined = statusQ.data
  const collectedSymbols = collectQ.data?.symbols ?? []

  return (
    <div className="mx-auto max-w-5xl space-y-6 p-4">
      <header>
        <h1 className="text-xl font-semibold">工具测试</h1>
        <p className="text-sm text-muted-foreground">
          Mock 与真实循环均从「分时决策 / 自选股 / 超买超卖」已启用的标的三个模块自动拉取标的，无需在此重复配置。
        </p>
      </header>

      <section className="rounded border p-4">
        <h2 className="mb-3 text-lg font-medium">标的来源（共享）</h2>
        <p className="mb-2 text-sm text-muted-foreground">
          点击下方任一标的，下方「Mock 落盘」「真实落盘」两个模块将分别用其展示分时数据：
        </p>
        {collectedSymbols.length === 0 ? (
          <p className="text-warn text-sm">
            当前无已启用标的 — 请在「分时决策 / 自选股 / 超买超卖」模块中开启至少一只。
          </p>
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {(collectQ.data?.items ?? []).map((it) => (
              <button
                key={it.symbol}
                type="button"
                className={
                  previewSymbol === it.symbol
                    ? 'inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] bg-primary text-primary-foreground'
                    : 'inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] bg-elevated hover:bg-elevated/80'
                }
                onClick={() => setPreviewSymbol(it.symbol)}
              >
                {it.name && <span>{it.name}</span>}
                <span className="font-mono">{it.symbol}</span>
              </button>
            ))}
          </div>
        )}
      </section>

      {/* ── 群推送播报设置 ── */}
      <section className="rounded border p-4">
        <h2 className="mb-3 text-lg font-medium">群推送播报</h2>
        <label className="inline-flex items-center gap-2 text-sm cursor-pointer">
          <input
            type="checkbox"
            checked={pushMaDetail}
            disabled={pushMaDetailMut.isPending}
            onChange={(e) => pushMaDetailMut.mutate(e.target.checked)}
          />
          播报加 MA 计算详情
        </label>
        <p className="mt-1 text-xs text-muted-foreground">
          开启后，飞书/企业微信群里的超买超卖信号会附带 MA5 完整算式（前 4 日收盘 + 现价）与偏离计算过程；关闭时正文只报现价、MA5、偏离与阈值。
        </p>
      </section>

      {/* ── Mock 落盘模块 ── */}
      <section className="rounded border p-4">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-lg font-medium">Mock 落盘</h2>
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <span
              className={
                status?.mock_running
                  ? 'inline-flex items-center gap-1 text-emerald-500'
                  : 'inline-flex items-center gap-1'
              }
            >
              <span
                className={
                  status?.mock_running
                    ? 'size-1.5 rounded-full bg-emerald-500'
                    : 'size-1.5 rounded-full bg-muted-foreground/50'
                }
              />
              {status?.mock_running ? '运行中' : '停止'}
            </span>
            <span className="font-mono">
              累计 tick {status?.mock_tick_count ?? 0}
            </span>
          </div>
        </div>
        <div className="space-y-3">
          <div>
            <span className="text-sm text-muted-foreground">数据模式</span>
            <div className="mt-1 flex flex-wrap gap-2">
              <button
                type="button"
                className={mode === 'random' ? BTN_SM_PRIMARY : BTN_SM_SECONDARY}
                onClick={() => changeMode('random')}
                disabled={putMock.isPending || !!status?.mock_running}
                title="随机游走生成价格"
              >
                随机模拟
              </button>
              <button
                type="button"
                className={mode === 'real' ? BTN_SM_PRIMARY : BTN_SM_SECONDARY}
                onClick={() => changeMode('real')}
                disabled={putMock.isPending || !!status?.mock_running}
                title="用最近 30 个交易日的真实 1 分钟 K 线重放某个交易日"
              >
                真实分时回放
              </button>
            </div>
          </div>

          {mode === 'real' && (
            <div>
              <span className="text-sm text-muted-foreground">
                回放日期
                <span className="ml-1 text-xs text-muted-foreground/70">
                  真实 1 分钟 K 线重放该交易日（腾讯/新浪源，约最近 50 个交易日；
                  近 3 日为 1 分钟粒度，近 21 日为 5 分钟，更早为 15 分钟）
                </span>
              </span>
              {replayDaysQ.data?.error ? (
                <p className="mt-1 text-warn text-xs">{replayDaysQ.data.error}</p>
              ) : replayDaysQ.isLoading ? (
                <p className="mt-1 text-xs text-muted-foreground/70">加载可用日期…</p>
              ) : (
                <select
                  className="mt-1 rounded border bg-elevated px-2 py-1 text-sm"
                  value={replayDate}
                  onChange={(e) => changeReplayDate(e.target.value)}
                  disabled={putMock.isPending || !!status?.mock_running}
                >
                  {!replayDate && <option value="">选择日期</option>}
                  {(replayDaysQ.data?.dates ?? []).map((d) => (
                    <option key={d} value={d}>
                      {d}
                    </option>
                  ))}
                </select>
              )}
              <p className="mt-1 text-xs text-muted-foreground/70">
                切换模式/日期需先停止 mock；盘口买卖失衡策略在回放模式下不产生信号（真实分钟线无盘口）。
              </p>
              <p className="mt-1 text-xs text-muted-foreground/70">
                真实分钟 K 线按「标的 + 日期」缓存在本地；「重置回放(保留缓存)」只清理回放产生的分时引用及分时决策/超买超卖信号，下次启动优先复用缓存，仅在缺失时重新抓取。
              </p>
            </div>
          )}

          <div>
            <span className="text-sm text-muted-foreground">加速倍率</span>
            <div className="mt-1 flex flex-wrap gap-2">
              {ACCELERATIONS.map((a) => (
                <button
                  key={a}
                  type="button"
                  className={acceleration === a ? BTN_SM_PRIMARY : BTN_SM_SECONDARY}
                  onClick={() => changeAcceleration(a)}
                  disabled={putMock.isPending}
                >
                  {a}x
                </button>
              ))}
            </div>
          </div>

          <div>
            <span className="text-sm text-muted-foreground">
              mock 时间起点
              <span className="ml-1 text-xs text-muted-foreground/70">
                北京钟面时间（1x 即真实交易节奏；最高 1200x）。美股全时段（美东 04:00 盘前）起点 =
                北京 {usPreBeijing(mode === 'real' && replayDate ? replayDate : undefined)}，夜盘（美东 20:00）起点 =
                北京 {usNightBeijing(mode === 'real' && replayDate ? replayDate : undefined)}，常规开盘美东 09:30 =
                北京 {usOpenBeijing(mode === 'real' && replayDate ? replayDate : undefined)}
                （夏令时/冬令时自动切换）
              </span>
            </span>
            <div className="mt-1 flex flex-wrap gap-2">
              {START_TIMES.map((t) => (
                <button
                  key={t}
                  type="button"
                  className={startTime === t ? BTN_SM_PRIMARY : BTN_SM_SECONDARY}
                  onClick={() => changeStartTime(t)}
                  disabled={putMock.isPending}
                >
                  {t}
                </button>
              ))}
            </div>
          </div>

          <div className="flex flex-wrap gap-2">
            {status?.mock_running ? (
              <button className={BTN_SECONDARY} onClick={() => stopMock.mutate()}>
                <Pause className="size-4" /> 停止 mock
              </button>
            ) : (
              <button
                className={BTN_PRIMARY}
                onClick={() => startMock.mutate()}
                disabled={startMock.isPending || collectedSymbols.length === 0}
                title={collectedSymbols.length === 0 ? '无已启用标的' : '启动 mock 循环'}
              >
                <Play className="size-4" /> 启动 mock
              </button>
            )}
            <button
              className={BTN_SECONDARY}
              onClick={() => clearMut.mutate('mock')}
            >
              <Trash2 className="size-4" /> 清空 mock 落盘
            </button>
            <button
              className={BTN_SECONDARY}
              onClick={() => resetReplayMut.mutate()}
              disabled={resetReplayMut.isPending || !!status?.mock_running}
              title={
                status?.mock_running
                  ? '请先停止 mock'
                  : '清空 mock 分时引用、分时决策/超买超卖信号与闸门；保留已抓取的真实分钟K线缓存'
              }
            >
              <RefreshCcw className="size-4" /> 重置回放(保留缓存)
            </button>
          </div>

          {previewSymbol && (
            <div className="pt-2">
              <StockIntradayChart
                symbol={previewSymbol.trim().toUpperCase()}
                date={chartDate}
                intradayKind="mock"
                height={480}
                refetchIntervalMs={status?.mock_running ? 3000 : false}
              />
            </div>
          )}
        </div>
      </section>

      {/* ── 真实落盘模块 ── */}
      <section className="rounded border p-4">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-lg font-medium">真实落盘</h2>
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <span
              className={
                status?.real_loop_running
                  ? 'inline-flex items-center gap-1 text-emerald-500'
                  : 'inline-flex items-center gap-1'
              }
            >
              <span
                className={
                  status?.real_loop_running
                    ? 'size-1.5 rounded-full bg-emerald-500'
                    : 'size-1.5 rounded-full bg-muted-foreground/50'
                }
              />
              {status?.real_loop_running ? '运行中' : '停止'}
            </span>
            <span className="font-mono">
              累计 tick {status?.real_tick_count ?? 0}
            </span>
          </div>
        </div>
        <p className="mb-3 text-sm text-muted-foreground">
          绕过全局开关与交易时段，按「分时行情配置」配置的间隔轮询勾选源（仅测试用）。
        </p>
        <div className="flex flex-wrap gap-2">
          {status?.real_loop_running ? (
            <button className={BTN_SECONDARY} onClick={() => stopReal.mutate()}>
              <Pause className="size-4" /> 停止真实循环
            </button>
          ) : (
            <button
              className={BTN_PRIMARY}
              onClick={() => startReal.mutate()}
              disabled={startReal.isPending || collectedSymbols.length === 0}
              title={collectedSymbols.length === 0 ? '无已启用标的' : '启动真实循环'}
            >
              <Play className="size-4" /> 启动真实循环
            </button>
          )}
          <button
            className={BTN_SECONDARY}
            onClick={() => clearMut.mutate('real')}
          >
            <Trash2 className="size-4" /> 清空 real 落盘
          </button>
          <button
            className={BTN_GHOST}
            onClick={() => {
              statusQ.refetch()
              collectQ.refetch()
            }}
          >
            <RefreshCcw className="size-4" />
          </button>
        </div>

        {previewSymbol && (
          <div className="pt-4">
            <StockIntradayChart
              symbol={previewSymbol.trim().toUpperCase()}
              date={todayStr}
              intradayKind="real"
              height={480}
              refetchIntervalMs={status?.real_loop_running ? 3000 : false}
            />
          </div>
        )}
      </section>

      {/* ── 公众号信息发送模块 ── */}
      <section className="rounded border p-4">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-lg font-medium">公众号信息发送</h2>
        </div>
        <p className="mb-3 text-sm text-muted-foreground">
          从 wewe-rss 抓取最新一篇公众号文章，推送到企业微信（测试用）。
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <button
            className={BTN_SECONDARY}
            onClick={() => wechatRawMut.mutate()}
            disabled={wechatRawMut.isPending || wechatAiMut.isPending}
          >
            <Send className="size-4" /> 原文直发
          </button>
          <button
            className={BTN_PRIMARY}
            onClick={() => wechatAiMut.mutate()}
            disabled={wechatAiMut.isPending || wechatRawMut.isPending}
          >
            <Sparkles className="size-4" /> AI 总结推送
          </button>
          {(wechatRawMut.isPending || wechatAiMut.isPending) && (
            <span className="text-xs text-muted-foreground">抓取并发送中…</span>
          )}
        </div>
      </section>
    </div>
  )
}

