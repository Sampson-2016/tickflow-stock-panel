// 公众号监控页 — 公众号源管理 + 手动触发 + 推送配置状态
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { BellRing, Plus, RefreshCcw, Send, Trash2, CheckCircle2 } from 'lucide-react'
import { useState } from 'react'
import { toast } from '@/components/Toast'
import {
  BTN_PRIMARY,
  BTN_SECONDARY,
  INPUT_CLS,
  wechatMonitorApi,
} from './api'

const QK = ['wechat-monitor'] as const

export function WechatMonitorPage() {
  const qc = useQueryClient()
  const [link, setLink] = useState('')

  const sourcesQ = useQuery({
    queryKey: [...QK, 'sources'],
    queryFn: wechatMonitorApi.sources,
    refetchInterval: 60_000,
  })
  const statusQ = useQuery({
    queryKey: [...QK, 'status'],
    queryFn: wechatMonitorApi.status,
    refetchInterval: 30_000,
  })

  const addMut = useMutation({
    mutationFn: (l: string) => wechatMonitorApi.addSource(l),
    onSuccess: (r) => {
      toast(`已添加公众号「${r.feed.name}」`, 'success')
      setLink('')
      qc.invalidateQueries({ queryKey: [...QK, 'sources'] })
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const delMut = useMutation({
    mutationFn: (id: string) => wechatMonitorApi.deleteSource(id),
    onSuccess: () => {
      toast('已删除', 'success')
      qc.invalidateQueries({ queryKey: [...QK, 'sources'] })
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const checkMut = useMutation({
    mutationFn: (useAi: boolean) => wechatMonitorApi.check(useAi),
    onSuccess: (r) => {
      if (r.pushed > 0) {
        toast(`已推送 ${r.pushed} 篇新文章到微信`, 'success')
      } else {
        toast(`无新文章（本轮检查 ${r.checked} 篇）`, 'success')
      }
      qc.invalidateQueries({ queryKey: [...QK, 'status'] })
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const baselineMut = useMutation({
    mutationFn: () => wechatMonitorApi.baseline(),
    onSuccess: (r) => toast(`已将 ${r.marked} 篇标记为已读`, 'success'),
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const testPushMut = useMutation({
    mutationFn: () => wechatMonitorApi.testPush(),
    onSuccess: () => toast('测试消息已发送，请查看企业微信', 'success'),
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const status = statusQ.data
  const sources = sourcesQ.data?.items ?? []

  return (
    <div className="mx-auto max-w-5xl space-y-6 p-4">
      <header>
        <h1 className="text-xl font-semibold">公众号监控</h1>
        <p className="text-sm text-muted-foreground">
          监控重点公众号，发现新文章后 AI 总结并推送到你的企业微信。
        </p>
      </header>

      {/* ── 运行状态 ── */}
      <section className="rounded border p-4">
        <h2 className="mb-3 text-lg font-medium">运行状态</h2>
        <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-3">
          <div className="rounded bg-elevated p-3">
            <div className="text-xs text-muted-foreground">企业微信</div>
            <div className={status?.wecom_configured ? 'text-emerald-500' : 'text-warn'}>
              {status?.wecom_configured ? '已配置' : '未配置'}
            </div>
          </div>
          <div className="rounded bg-elevated p-3">
            <div className="text-xs text-muted-foreground">AI 总结（复用复盘模型）</div>
            <div className={status?.ai_configured ? 'text-emerald-500' : 'text-muted-foreground'}>
              {status?.ai_configured ? '已配置' : '未配置（原文直发）'}
            </div>
          </div>
          <div className="rounded bg-elevated p-3">
            <div className="text-xs text-muted-foreground">定时监控</div>
            <div className={status?.thread_running ? 'text-emerald-500' : 'text-muted-foreground'}>
              {status?.thread_running ? `运行中 · 每 ${Math.round((status?.interval_sec ?? 900) / 60)} 分钟` : '未运行'}
            </div>
          </div>
          <div className="rounded bg-elevated p-3">
            <div className="text-xs text-muted-foreground">公众号源</div>
            <div className="font-mono">{sources.length}</div>
          </div>
          <div className="rounded bg-elevated p-3">
            <div className="text-xs text-muted-foreground">已见文章</div>
            <div className="font-mono">{status?.seen_count ?? 0}</div>
          </div>
          <div className="rounded bg-elevated p-3">
            <div className="text-xs text-muted-foreground">wewe-rss</div>
            <div className="truncate font-mono text-xs">{status?.wewe_base_url ?? '-'}</div>
          </div>
        </div>
      </section>

      {/* ── 公众号源管理 ── */}
      <section className="rounded border p-4">
        <h2 className="mb-3 text-lg font-medium">公众号源</h2>
        <div className="mb-3 flex gap-2">
          <input
            className={INPUT_CLS}
            placeholder="粘贴公众号文章分享链接，如 https://mp.weixin.qq.com/s/xxxx"
            value={link}
            onChange={(e) => setLink(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && link.trim()) addMut.mutate(link.trim())
            }}
          />
          <button
            className={BTN_PRIMARY}
            onClick={() => link.trim() && addMut.mutate(link.trim())}
            disabled={addMut.isPending || !link.trim()}
          >
            <Plus className="size-4" /> 添加
          </button>
        </div>

        {sources.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            还没有公众号源。粘贴一篇文章链接即可添加（首次需在 wewe-rss 后台扫码绑定微信读书）。
          </p>
        ) : (
          <ul className="divide-y">
            {sources.map((s) => (
              <li key={s.id} className="flex items-center justify-between py-2">
                <div className="flex items-center gap-3">
                  {s.cover ? (
                    <img src={s.cover} alt="" className="size-8 rounded-full object-cover" />
                  ) : (
                    <div className="grid size-8 place-items-center rounded-full bg-elevated text-xs">
                      {(s.name || '号').slice(0, 1)}
                    </div>
                  )}
                  <div>
                    <div className="text-sm font-medium">{s.name}</div>
                    {s.intro && (
                      <div className="max-w-md truncate text-xs text-muted-foreground">{s.intro}</div>
                    )}
                  </div>
                </div>
                <button
                  className="inline-flex size-8 items-center justify-center rounded-btn text-secondary hover:bg-elevated hover:text-red-500"
                  onClick={() => delMut.mutate(s.id)}
                  title="删除该公众号源"
                >
                  <Trash2 className="size-4" />
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* ── 手动操作 ── */}
      <section className="rounded border p-4">
        <h2 className="mb-3 text-lg font-medium">手动操作</h2>
        <div className="flex flex-wrap gap-2">
          <button
            className={BTN_PRIMARY}
            onClick={() => checkMut.mutate(true)}
            disabled={checkMut.isPending}
            title="检查新文章，AI 总结后推送"
          >
            <Send className="size-4" /> 检查并 AI 总结推送
          </button>
          <button
            className={BTN_SECONDARY}
            onClick={() => checkMut.mutate(false)}
            disabled={checkMut.isPending}
            title="检查新文章，跳过 AI 直接原文推送"
          >
            <BellRing className="size-4" /> 检查并原文直发
          </button>
          <button
            className={BTN_SECONDARY}
            onClick={() => testPushMut.mutate()}
            disabled={testPushMut.isPending}
          >
            <CheckCircle2 className="size-4" /> 测试推送通道
          </button>
          <button
            className={BTN_SECONDARY}
            onClick={() => baselineMut.mutate()}
            disabled={baselineMut.isPending}
            title="把当前所有文章标记为已读，避免首次推送历史文章"
          >
            <RefreshCcw className="size-4" /> 建立已读基线
          </button>
        </div>

        {status?.last_run?.ts ? (
          <p className="mt-3 text-xs text-muted-foreground">
            最近检查：{new Date(status.last_run.ts * 1000).toLocaleString()}，发现{' '}
            {status.last_run.new_count} 篇新文章
            {status.last_run.error ? ` · 有错误：${status.last_run.error}` : ''}
          </p>
        ) : null}
      </section>
    </div>
  )
}
