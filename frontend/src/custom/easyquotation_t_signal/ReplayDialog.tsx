import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Modal } from '@/components/Modal'
import { tSignalApi, T_SIGNAL_KIND_LABELS, type TSignalConfig } from './api'

const field = 'block w-full min-w-0 mt-1 px-2 py-1.5 rounded-btn border border-border bg-elevated text-foreground'
const side = (s: string) => s === 'buy' ? '先买' : '先卖'

export function ReplayDialog({ symbol, config, onClose }: { symbol: string; config?: TSignalConfig | null; onClose: () => void }) {
  const us = symbol.endsWith('.US')
  const hk = symbol.endsWith('.HK')
  const cn = !us && !hk
  const [mode, setMode] = useState('managed')
  const override = config?.symbol_overrides[symbol]
  const [trade, setTrade] = useState<string>(override?.trade_mode ?? config?.trade_mode ?? 'base')
  const [asset, setAsset] = useState<string>(override?.trade_asset ?? (symbol === '513310.SH' ? 'etf_t0' : symbol === '588330.SH' ? 'etf' : 'stock'))
  const day = trade === 'day'
  const replay = useMutation({ mutationFn: (params: Parameters<typeof tSignalApi.replay>[1]) =>
    tSignalApi.replay(symbol, params) })
  const r = replay.data
  const incomplete = r?.days.some(d => d.unresolved)
  return (
    <Modal onClose={onClose} labelledBy="replay-heading"
      panelClassName="w-[95vw] max-w-[920px] max-h-[90vh] flex flex-col bg-surface border border-border rounded-card shadow-xl">
      <div className="flex justify-between items-center px-5 py-3 border-b border-border">
        <h2 id="replay-heading" className="text-sm font-medium">分时回测 · {symbol}</h2>
        <button type="button" className="text-xs text-muted hover:text-foreground" onClick={onClose}>关闭</button>
      </div>
      <div className="overflow-y-auto p-4 space-y-4 text-xs">
        <form onChange={() => replay.reset()} onSubmit={e => {
          e.preventDefault()
          const data = new FormData(e.currentTarget)
          const num = (key: string) => Number(data.get(key))
          replay.mutate({
            gated: data.has('gated'), mode, strategy: String(data.get('strategy')), asset,
            trade_mode: trade === 'fixed' ? undefined : day ? 'day' : 'base',
            risk: config?.risk, cross_border: override?.cross_border,
            qty: trade === 'fixed' ? num('qty') : us ? 1 : hk ? num('lot') : asset === 'bond' ? 10 : 100,
            inventory: day ? 0 : num('inventory'),
            hold: num('hold') || 15, days: num('days'), slippage: num('slippage'), lot: hk ? num('lot') : 100,
            end: String(data.get('end') || '') || undefined, all_in: data.has('all_in'),
            etf_limit: num('etf_limit') || 10,
          })
        }}>
          <fieldset disabled={replay.isPending} className="grid grid-cols-2 md:grid-cols-4 gap-3 text-secondary">
            <label>交易与仓位<select className={field} value={trade} onChange={e => setTrade(e.target.value)}>
              <option value="base">底仓做 T · ATR</option><option value="day">空仓日内 · ATR</option>
              <option value="fixed">旧版固定数量 · 无资金风控</option>
            </select></label>
            <label>退出规则<select className={field} value={mode} onChange={e => setMode(e.target.value)}>
              <option value="managed">新版 · 主动闭环</option><option value="fixed">新版 · 固定持有</option>
              <option value="legacy">旧版 · 等待反向信号</option>
            </select></label>
            <label>回测策略<select name="strategy" className={field}>
              <option value="both">两套组合</option><option value="vwap_z">标准化回归</option>
              <option value="vwap_pullback">顺势回踩</option>
            </select></label>
            <label>品种（请核对）<select className={field} value={asset} onChange={e => setAsset(e.target.value)}>
              <option value="stock">{us ? '美股 / ETF' : hk ? '港股通股票' : '股票 T+1'}</option>
              {!us && <option value="etf">{hk ? '港股通 ETF' : 'ETF T+1'}</option>}
              {cn && <><option value="etf_t0">ETF T+0</option><option value="bond">可转债</option></>}
            </select></label>
            <label>截至日期（当地）<input type="date" name="end" className={field} /></label>
            <label>最近有记录天数<input className={field} type="number" name="days" min="1" max="30" defaultValue="5" required /></label>
            {trade === 'fixed' && <label>每笔数量（股/份/张）<input className={field} type="number" name="qty" min="1" defaultValue={us ? 10 : 100} required /></label>}
            {!day && <label>每日可卖底仓数量<input className={field} type="number" name="inventory" min={trade === 'base' ? 1 : 0} defaultValue={us ? 10 : 100} required /></label>}
            {mode === 'fixed' && <label>持有交易分钟<input className={field} type="number" name="hold" min="1" max="60" defaultValue="15" required /></label>}
            <label>单边滑点（基点）<input className={field} type="number" name="slippage" min="0" max="100" step="any" defaultValue="2" required /></label>
            {hk && <label>每手股数（请核对）<input className={field} type="number" name="lot" min="1" defaultValue={override?.trade_lot ?? 100} required /></label>}
            {cn && asset.startsWith('etf') && <label>ETF 涨跌幅限制<select name="etf_limit" defaultValue={symbol === '588330.SH' ? 20 : 10} className={field}><option value="10">10%</option><option value="20">20%</option></select></label>}
            {cn && <label className="flex items-center gap-2 col-span-2"><input type="checkbox" name="all_in" />佣金已包含经手费和证管费</label>}
            <label className="flex items-center gap-2 col-span-2"><input type="checkbox" name="gated" defaultChecked />采用默认评分、波段过滤、冷却和分时预算</label>
          </fieldset>
          <p className="text-muted leading-5 my-3">
            {us ? '美东常规时段，每边 1 美元。' : hk ? '按港股通成本提示估算，港元计价，未计汇兑。' : '人民币计价，按成本提示免最低佣金。T+1 每轮扣减可卖底仓。'}
            {trade !== 'fixed' && config && <>单票独立资金池 ¥{config.risk.pool.toLocaleString()}，单笔风险 ¥{config.risk.per_trade}，折溢价过滤{config.risk.filter_iopv ? '开启' : '关闭'}。空仓日内只先买，限当日回转品种。</>}按已结束分钟的收盘价和增量成交量估算 VWAP，断档后重新预热。
            信号按默认筛选，风控按当前配置，不读取实盘持仓。开平仓均按信号后下一交易分钟首条快照估算成交，不叠仓。
          </p>
          <button className="px-4 py-2 rounded-btn bg-accent text-white disabled:opacity-50" disabled={replay.isPending}>
            {replay.isPending ? '计算中…' : '运行回测'}
          </button>
        </form>
        {replay.error && <p role="alert" className="text-bear">{replay.error.message}</p>}
        {r && (r.days.every(d => !d.bars) ? <p>所选范围没有可回放的真实常规时段快照。已排除模拟、历史补全和港股延迟源。</p> :
          <section className="space-y-3" aria-live="polite">
            <div className="overflow-x-auto"><table className="w-full text-right tabular-nums">
              <thead><tr>{['同一行情','已平 / 已开','闭环率','已平净额','含未平估值 · '+r.currency].map(h => <th className="p-1" key={h}>{h}</th>)}</tr></thead>
              <tbody>{[r, r.baseline].map((a,i) => <tr className="border-t border-border" key={i}>
                <td className="p-2">{i ? '旧双 VWAP' : '本次配置'}</td>
                <td>{a.count} / {a.opened}</td><td>{a.closure == null ? '—' : (a.closure*100).toFixed(1)+'%'}</td>
                <td>{a.count ? a.net.toFixed(2) : '—'}</td><td>{a.opened ? a.marked?.toFixed(2) ?? '缺收盘数据' : '—'}</td>
              </tr>)}</tbody>
            </table></div>
            <p className="text-muted">旧双 VWAP 等待反向信号。未平仓按最后一个常规交易分钟末价估值，扣估算双边费用，不代表成交。下方仅统计本次已平仓交易。</p>
            {incomplete && <p className="text-amber-500">存在未结算交易，以下仅统计已配对交易，不能代表完整盈亏。</p>}
            <div className="grid grid-cols-2 md:grid-cols-6 gap-2">
              {[
                ['净收益 · ' + r.currency, r.count ? r.net.toFixed(2) : '—'],
                ['已配对 / 盈利', r.count + ' / ' + r.wins],
                ['单笔净收益', r.expected?.toFixed(2) ?? '—'],
                ['平均盈亏比', r.payoff?.toFixed(2) ?? '—'],
                ['双边费用', r.fees.toFixed(2)],
                ['平仓最大回撤', r.drawdown.toFixed(2)],
              ].map(([label, value]) => <div className="p-3 bg-elevated rounded-btn" key={label}>
                <div className="text-muted">{label}</div><div className="mt-1 font-mono text-base">{value}</div>
              </div>)}
            </div>
            {r.days.map(d => <div key={d.date} className="space-y-2">
              <p>{d.date} · {d.bars} 分钟 · 净额 {d.trades.reduce((sum, t) => sum + t.net, 0).toFixed(2)} · {d.signals} 个候选 · 跳过 {d.blocked} · 配对 {d.trades.length}</p>
              {Object.entries(d.rejections ?? {}).map(([k,v]) => <span key={k} className="text-amber-500 mr-3">{k} × {v}</span>)}
              {d.unresolved && <p className="text-amber-500">{d.unresolved.time} {side(d.unresolved.side)} {d.unresolved.price.toFixed(3)}，未平仓，未等到退出、行情缺口或不可成交。估值 {d.unresolved.mark?.toFixed(2) ?? '未知'}。</p>}
              {!!d.trades.length && <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-right">
                <thead className="text-muted"><tr>{['信号分钟','策略','方向','数量','入场 / 价格','退出 / 价格','原因','分钟','最大浮盈 / 浮亏','费用','净收益','净收益率'].map(h => <th key={h} className="p-1 font-normal">{h}</th>)}</tr></thead>
                <tbody>{d.trades.map(t => <tr key={t.entry_time} className="border-t border-border tabular-nums">
                  <td>{t.signal}</td><td className="p-2">{T_SIGNAL_KIND_LABELS[t.kind]}</td><td>{side(t.side)}</td><td>{t.qty}</td>
                  <td className="px-2">{t.entry_time} / {t.entry.toFixed(3)}</td><td>{t.exit_time} / {t.exit.toFixed(3)}</td>
                  <td className="px-2">{t.reason}{t.halt && ' · ' + t.halt}</td><td>{t.minutes}</td>
                  <td>{t.mfe.toFixed(2)}% / {t.mae.toFixed(2)}%</td>
                  <td className="px-2">{t.fees.toFixed(2)}</td><td>{t.net.toFixed(2)}</td><td>{t.pct.toFixed(3)}%</td>
                </tr>)}</tbody>
              </table></div>}
            </div>)}
            <p className="text-muted">仅含本地真实快照，跳过底仓不足、重叠、时间不足或无法成交的信号。未模拟盘口深度和资金余额。每个交易日独立计算。</p>
          </section>)}
      </div>
    </Modal>
  )
}
