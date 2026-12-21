import {
  Activity,
  BarChart3,
  BookOpenCheck,
  Database,
  FileText,
  Flame,
  Gauge,
  History,
  Landmark,
  LayoutDashboard,
  LayoutGrid,
  LineChart,
  MessageCircle,
  Pickaxe,
  RadioTower,
  ScanSearch,
  Siren,
  Sparkles,
  Star,
  TrendingUp,
  Zap,
  Layers3,
  type LucideIcon,
} from 'lucide-react'

export type CoreNavItem = {
  to: string
  label: string
  icon: LucideIcon
}

/**
 * 核心页面导航（侧边栏与「设置 → 菜单」共用同一份定义，
 * 新增内置页面只需改这里，菜单设置会自动同步）。
 */
export const CORE_NAV: readonly CoreNavItem[] = [
  { to: '/',                label: '看板',     icon: LayoutDashboard },
  { to: '/watchlist',  label: '自选',   icon: Star },
  { to: '/screener',   label: '策略',   icon: ScanSearch },
  { to: '/backtest',   label: '回测', icon: History },
  { to: '/mining',     label: '挖掘', icon: Pickaxe },
  { to: '/stock-analysis',    label: '个股分析', icon: TrendingUp },
  { to: '/tools/etf-watch', label: 'ETF 观察', icon: LineChart },
  { to: '/limit-ladder', label: '连板梯队', icon: Flame },
  { to: '/zt-monitor', label: '涨停监控', icon: Zap },
  { to: '/concept-analysis', label: '概念分析', icon: Layers3 },
  { to: '/industry-analysis', label: '行业分析', icon: Landmark },
  { to: '/financials', label: '财务分析', icon: FileText },
  { to: '/monitor', label: '监控中心', icon: RadioTower },
  { to: '/regime', label: '市场环境', icon: Gauge },
  { to: '/tools/fear-greed', label: '恐惧贪婪', icon: Activity },
  { to: '/abnormal', label: '异动监控', icon: Siren },
  { to: '/review',      label: '复盘',   icon: BookOpenCheck },
  { to: '/indices', label: '指数', icon: BarChart3 },
  { to: '/data',       label: '数据',   icon: Database },
  { to: '/tools/jiucai', label: '韭菜公社', icon: MessageCircle },
  { to: '/tools/yuntu', label: '大盘云图', icon: LayoutGrid },
  { to: '/tools/wencai', label: '问财', icon: Sparkles },
]
