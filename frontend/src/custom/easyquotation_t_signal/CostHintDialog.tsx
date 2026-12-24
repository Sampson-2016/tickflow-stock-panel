import { useRef, useState } from 'react'
import { Calculator, X } from 'lucide-react'
import { Modal } from '@/components/Modal'

type CostCurrency = 'CNY' | 'HKD' | 'USD'

interface CostItem {
  key: string
  label: string
  currency: CostCurrency
  buyRatePct: number
  sellRatePct: number
  fixedRoundTrip: number
  composition: string
}

const COST_ITEMS: CostItem[] = [
  {
    key: 'sh-a',
    label: '沪市 A 股',
    currency: 'CNY',
    buyRatePct: 0.01441,
    sellRatePct: 0.06441,
    fixedRoundTrip: 0,
    composition: '佣金0.016% · 过户0.002% · 经手0.00682% · 证管0.004% · 卖出印花0.05%',
  },
  {
    key: 'sz-a',
    label: '深市 A 股',
    currency: 'CNY',
    buyRatePct: 0.01341,
    sellRatePct: 0.06341,
    fixedRoundTrip: 0,
    composition: '佣金0.016% · 过户免收 · 经手0.00682% · 证管0.004% · 卖出印花0.05%',
  },
  {
    key: 'bse-a',
    label: '北交所 A 股',
    currency: 'CNY',
    buyRatePct: 0.0205,
    sellRatePct: 0.0705,
    fixedRoundTrip: 0,
    composition: '佣金0.01% · 经手0.025% · 证管0.004% · 过户0.002% · 卖出印花0.05%',
  },
  {
    key: 'etf',
    label: '场内 ETF',
    currency: 'CNY',
    buyRatePct: 0.0085,
    sellRatePct: 0.0085,
    fixedRoundTrip: 0,
    composition: '佣金0.009% · 经手0.008%',
  },
  {
    key: 'convertible-bond',
    label: '可转债',
    currency: 'CNY',
    buyRatePct: 0.009,
    sellRatePct: 0.009,
    fixedRoundTrip: 0,
    composition: '佣金0.01% · 经手0.008%',
  },
  {
    key: 'hk-stock',
    label: '港股通股票',
    currency: 'HKD',
    buyRatePct: 0.1177,
    sellRatePct: 0.1177,
    fixedRoundTrip: 1,
    composition: '佣金0.01% · 印花0.2% · 交易费0.0113% · 征费0.0054% · 会财局0.0003% · 交收费0.0084% · 系统费HK$0.5/边',
  },
  {
    key: 'hk-etf',
    label: '港股通 ETF',
    currency: 'HKD',
    buyRatePct: 0.0177,
    sellRatePct: 0.0177,
    fixedRoundTrip: 1,
    composition: '佣金0.01% · 交易费0.0113% · 征费0.0054% · 会财局0.0003% · 交收费0.0084% · 系统费HK$0.5/边',
  },
  {
    key: 'us-stock', label: '美股', currency: 'USD',
    buyRatePct: 0, sellRatePct: 0, fixedRoundTrip: 2,
    composition: '按每次买卖各 1 美元估算',
  },
]

function breakEvenPct(buyRatePct: number, sellRatePct: number): number {
  const buyRate = buyRatePct / 100
  const sellRate = sellRatePct / 100
  return ((1 + buyRate) / (1 - sellRate) - 1) * 100
}

function formatMoney(value: number, currency: CostCurrency): string {
  const prefix = currency === 'HKD' ? 'HK$' : currency === 'USD' ? 'US$' : '¥'
  return `${prefix}${value.toLocaleString('zh-CN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`
}

export function CostHintDialog({ onClose }: { onClose: () => void }) {
  const [amountRaw, setAmountRaw] = useState('100000')
  const inputRef = useRef<HTMLInputElement>(null)
  const parsedAmount = Number(amountRaw)
  const amountValid = amountRaw.trim() !== '' && Number.isFinite(parsedAmount) && parsedAmount > 0

  return (
    <Modal
      onClose={onClose}
      labelledBy="cost-hint-title"
      initialFocusRef={inputRef}
      panelClassName="w-[94vw] max-w-[780px] max-h-[88vh] flex flex-col bg-surface border border-border rounded-card shadow-xl"
    >
      <div className="flex items-center justify-between px-5 py-4 border-b border-border shrink-0">
        <h3 id="cost-hint-title" className="text-sm font-medium text-foreground flex items-center gap-2">
          <Calculator className="h-4 w-4 text-accent" /> 做 T 成本提示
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

      <div className="p-5 overflow-y-auto space-y-4">
        <div className="rounded-btn border border-border bg-elevated/40 p-3">
          <label htmlFor="cost-hint-amount" className="block text-xs text-muted mb-1.5">
            买入总额（人民币 / 港元）
          </label>
          <input
            ref={inputRef}
            id="cost-hint-amount"
            type="number"
            min="0"
            step="1000"
            inputMode="decimal"
            value={amountRaw}
            onChange={(e) => setAmountRaw(e.target.value)}
            placeholder="输入买入总额，如 100000"
            className="w-full h-9 px-3 rounded-btn bg-surface border border-border text-sm text-foreground font-mono focus:outline-none focus:ring-1 focus:ring-accent"
          />
          <p className="mt-1.5 text-[11px] leading-relaxed text-muted">
            A 股 / ETF / 可转债 / 北交所按人民币金额计算；港股通按港元、美股按美元计算。下方按买入总额给出双边费用。
          </p>
        </div>

        <div className="overflow-x-auto rounded-card border border-border">
          <table className="w-full min-w-[560px] text-xs">
            <thead className="bg-elevated/60 text-muted">
              <tr>
                <th className="text-left px-3 py-2 font-medium">类型与费用构成</th>
                <th className="text-right px-3 py-2 font-medium whitespace-nowrap">保本涨幅</th>
                <th className="text-right px-3 py-2 font-medium whitespace-nowrap">买入总额对应双边成本</th>
              </tr>
            </thead>
            <tbody>
              {COST_ITEMS.map((item) => {
                const stampRounding = item.key === 'hk-stock' && amountValid
                  ? (Math.ceil(parsedAmount / 1000) - parsedAmount / 1000) * 2 : 0
                const fixed = item.fixedRoundTrip + stampRounding
                const be = fixed && !amountValid ? null : breakEvenPct(
                  item.buyRatePct + (amountValid ? fixed / parsedAmount * 100 : 0), item.sellRatePct,
                )
                const roundTripPct = item.buyRatePct + item.sellRatePct
                const amountCost = amountValid
                  ? (parsedAmount * roundTripPct) / 100 + fixed
                  : null
                return (
                  <tr key={item.key} className="border-t border-border/70 align-top">
                    <td className="px-3 py-2">
                      <div className="flex items-center gap-1.5">
                        <span className="font-medium text-foreground">{item.label}</span>
                        <span className="rounded bg-muted/40 px-1 text-[10px] text-muted">{item.currency}</span>
                      </div>
                      <div className="mt-0.5 text-[10px] leading-relaxed text-muted">{item.composition}</div>
                    </td>
                    <td className="px-3 py-2 text-right font-mono whitespace-nowrap">{be == null ? '—' : be.toFixed(3) + '%'}</td>
                    <td className="px-3 py-2 text-right whitespace-nowrap">
                      {amountCost == null ? (
                        <span className="text-muted">—</span>
                      ) : (
                        <div className="font-mono font-medium text-foreground">
                          {formatMoney(amountCost, item.currency)}
                        </div>
                      )}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>

        <ul className="space-y-1 text-[11px] leading-relaxed text-muted">
          <li>· 按等额买卖估算，含固定费用，港股通股票印花税按每边向上取整估算。</li>
          <li>· 港股通另含双边各 0.5 港元交易系统使用费，未含人民币结算换汇点差。</li>
          <li>· 佣金按免最低费率计算；若券商佣金已包含规费，请以实际交割单为准。</li>
        </ul>
      </div>
    </Modal>
  )
}
