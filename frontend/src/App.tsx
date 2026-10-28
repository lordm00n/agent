import { useState } from 'react'

import { GlobalSidebar, type SidebarTab } from '@/components/layout/GlobalSidebar'
import { AgentsPage } from '@/features/agents/AgentsPage'
import { ChatPage } from '@/features/chat/ChatPage'

// 最小 Tab 切换:两个页面常驻挂载、非活动页 CSS 隐藏 —— 切 Tab 不丢内存态
// (对话历史、流式中的 SSE 均保留),代价是隐藏页仍占内存,可接受。
function App() {
  const [tab, setTab] = useState<SidebarTab>('chat')
  return (
    <div className="flex h-dvh overflow-hidden">
      <GlobalSidebar activeTab={tab} onTabChange={setTab} />
      <div className={tab === 'chat' ? 'flex min-w-0 flex-1' : 'hidden'}>
        <ChatPage tabActive={tab === 'chat'} />
      </div>
      <div className={tab === 'agents' ? 'flex min-w-0 flex-1' : 'hidden'}>
        <AgentsPage tabActive={tab === 'agents'} />
      </div>
    </div>
  )
}

export default App
