import { useMutation } from '@tanstack/react-query'
import { tSignalApi, type TSignalItem } from './api'

type Cycle = NonNullable<Awaited<ReturnType<typeof tSignalApi.recent>>['cycles']>[string]
const field = 'block w-full min-w-0 p-1 rounded-btn bg-elevated border border-border'

export function CycleForm({ symbol, signal, cycle, done }: {
  symbol: string; signal?: TSignalItem; cycle?: Cycle; done: () => void
}) {
  const us = symbol.endsWith('.US')
  const hk = symbol.endsWith('.HK')
  const closing = cycle?.active
  const hint = signal?.proposal
  const day = hint?.mode === 'day'
  const save = useMutation({
    mutationFn: (data: FormData) => tSignalApi.cycle(symbol, {
      action: closing ? 'close' : 'open',
      signal_ms: closing ? cycle.signal_ms : signal!.ts_ms,
      price: Number(data.get('price')),
      order: closing ? undefined : {
        asset: String(data.get('asset')), qty: Number(data.get('qty')),
        inventory: Number(data.get('inventory')), lot: hk ? Number(data.get('lot')) : 100,
      },
    }),
    onSuccess: done,
  })
  if (!closing && (!signal || signal.ts_ms <= (cycle?.closed ?? 0))) return null
  return <form className="text-xs space-y-2 mt-2" onSubmit={e => {
    e.preventDefault()
    save.mutate(new FormData(e.currentTarget))
  }}>
    <p>{closing ? [symbol, cycle.day, cycle.side === 'buy' ? '待卖回' : '待回补',
      cycle.price + ' × ' + cycle.order.qty, cycle.reason || '跟踪中'].join(' · ')
      : '实际成交后登记，未成交请直接关闭。仅记录，不下单。'}</p>
    <fieldset disabled={save.isPending} className="grid grid-cols-2 gap-2 items-end">
      <label>{closing ? '整笔平仓价' : '开仓成交价'}<input className={field} type="number" step="any" min="0.000001" name="price" required /></label>
      {!closing && <>
        <label>品种<select name="asset" defaultValue={hint?.asset} className={field}>
          <option value="stock">{us ? '股票 / ETF' : hk ? '港股通股票' : '股票 T+1'}</option>
          {!us && <option value="etf">{hk ? '港股通 ETF' : 'ETF T+1'}</option>}
          {!us && !hk && <><option value="etf_t0">ETF T+0</option><option value="bond">可转债</option></>}
        </select></label>
        <label>成交数量<input className={field} type="number" min="1" name="qty" defaultValue={hint?.qty} required /></label>
        <label>日初可卖底仓<input className={field} type="number" min="0" name="inventory" readOnly={day} defaultValue={day ? 0 : undefined} required /></label>
        {hk && <label>每手股数<input className={field} type="number" min="1" name="lot" defaultValue={hint?.lot} required /></label>}
      </>}
      <button className="bg-accent text-white rounded-btn py-1 disabled:opacity-50">
        {save.isPending ? '登记中…' : closing ? '确认已平仓' : '确认已开仓'}
      </button>
    </fieldset>
    {save.error && <p role="alert" className="text-bear">{save.error.message}</p>}
  </form>
}
