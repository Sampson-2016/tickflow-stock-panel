import { Flame } from 'lucide-react'
import type { FrontendExtension } from '@/extensions/types'
import { HotListPage } from './HotListPage'
import { HotListTestPage } from './HotListTestPage'

const extension: FrontendExtension = {
  id: 'hotlist.aggregator',
  apiVersion: 1,
  routes: [
    { id: 'hotlist', path: '/hotlist', component: HotListPage },
    // 隐藏路由: 人工测试台 (不进导航)
    { id: 'hotlist-test', path: '/hotlist-test', component: HotListTestPage },
  ],
  navigation: [
    {
      id: 'hotlist-nav',
      routeId: 'hotlist',
      label: '人气榜',
      icon: Flame,
      order: 480,
    },
  ],
}

export default extension
