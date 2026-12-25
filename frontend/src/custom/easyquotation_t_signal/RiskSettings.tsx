import { useMutation } from '@tanstack/react-query'
import { tSignalApi, type TSignalConfig } from './api'

export const riskField = 'w-full min-w-0 p-1.5 rounded-btn bg-elevated border border-border text-foreground'
const labels = {
  pool: '资金池（元）', order_limit: '单笔金额上限（元）', per_trade: '单笔计划风险（元）',
  daily: '当日亏损熔断（元）', consecutive: '连续亏损熔断（笔）', premium: '折溢价绝对值上限（%）',
  usd: '每美元折合人民币', hkd: '每港元折合人民币',
}
type Risk = TSignalConfig['risk']
export function RiskSettings({ value, onChange }: {value: Risk; onChange: (r: Risk) => void}) {
  return <div className="grid grid-cols-2 gap-2 text-xs mt-2 mb-4">
    {(Object.keys(labels) as (keyof typeof labels)[]).map(k => <label key={k}>{labels[k]}
      <input className={riskField} type="number" min="0" step={k === 'consecutive' ? '1' : 'any'}
        value={value[k] || ''} onChange={e => onChange({...value, [k]: Number(e.target.value)})} />
    </label>)}
    <label className="col-span-2"><input type="checkbox" checked={value.filter_iopv}
      onChange={e => onChange({...value, filter_iopv: e.target.checked})} /> 跨境 ETF 折溢价过滤 · 无有效 IOPV 暂停开仓</label>
    <p className="col-span-2 text-muted">汇率为手动估算。仅统计已登记成交，日亏按已平净损益，持仓另预留止损风险。熔断不阻止退出。</p>
  </div>
}

export function IopvInput({symbol}: {symbol: string}) {
  const submit = useMutation({mutationFn: ({price, ts}: {price: number; ts: number}) => tSignalApi.iopv(symbol, price, ts)})
  return <details className="text-xs">
    <summary className="cursor-pointer text-accent">录入 IOPV</summary>
    <form className="flex items-end gap-2 flex-wrap" onSubmit={e => {
      e.preventDefault()
      const data = new FormData(e.currentTarget)
      const stamp = new Date()
      const [h,m,s] = String(data.get('time')).split(':').map(Number)
      stamp.setHours(h,m,s || 0,0)
      submit.mutate({price: Number(data.get('value')), ts: stamp.getTime()})
    }}>
      <label>{symbol} 每份参考净值<input className={riskField} type="number" step="any" min="0.000001" name="value" required /></label>
      <label>发布时间（本机时间，60 秒内）<input className={riskField} type="time" step="1" name="time" required /></label>
      <button className="rounded-btn bg-accent text-white p-2" disabled={submit.isPending}>提交</button>
      {submit.error && <span role="alert">{submit.error.message}</span>}
      {submit.data && <span>已记录 {submit.data.value} · {new Date(submit.data.ts_ms).toLocaleTimeString()}</span>}
    </form>
  </details>
}
