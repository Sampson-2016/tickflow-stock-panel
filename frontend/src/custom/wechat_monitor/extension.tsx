import { Newspaper } from 'lucide-react'
import type { FrontendExtension } from '@/extensions/types'
import { WechatMonitorPage } from './WechatMonitorPage'

const extension: FrontendExtension = {
  id: 'wechat.monitor',
  apiVersion: 1,
  routes: [
    {
      id: 'wechat-monitor',
      path: '/wechat-monitor',
      component: WechatMonitorPage,
    },
  ],
  navigation: [
    {
      id: 'wechat-monitor-nav',
      routeId: 'wechat-monitor',
      label: '公众号监控',
      icon: Newspaper,
      order: 490,
    },
  ],
}

export default extension
