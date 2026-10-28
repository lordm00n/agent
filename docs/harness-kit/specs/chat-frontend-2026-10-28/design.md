# 对话前端页面设计

- 日期:2026-10-28
- 状态:已批准(brainstorm 五项澄清 + 方案一「经典双栏工作台」,Pencil 设计稿已确认)
- 设计稿:`frontend/designs/agent-website.pen` 中「对话页」(`lu0bY`)、「对话页 · 空状态」(`kfsrq`)、「对话页 · 筛选展开」(`AUuHo`);可复用组件「对话列表项」(`J8yVvO`)、「Tool Call 卡片」(`INNBz`)、「Agent 头像」(`J9kGb`)
- 关联 guardrail:`docs/llmwiki/guardrails/general-test-required.md`(must:行为改动附带带意图注释的测试)、`backend-logic-placement.md`(本次不改后端,仅引用其既有分工)
- 后端契约(已存在,不改动):`GET /api/v1/agents`、`POST /api/v1/agents/{agent_id}/chat`(SSE),见 `backend/server/api/routes/{agents,chat}.py`、`backend/server/agent/events.py`

## 1. 目标 / 非目标

### 目标

1. 用 shadcn UI 在 `frontend/` 落地对话页,替换当前 Vite 模板页:沿用既有页面的三区布局——全站侧边栏 240px + 会话列表 300px + 对话内容区(余下约 900px),1440×1024 设计稿为准。会话列表只在选中「对话」Tab 时出现(与既有 Agents 等页面共用同一侧边栏,仅激活态不同)。
2. 会话列表栏顶部 Agent 筛选下拉含「全部 Agent」;下方「新建对话」按钮与对话列表。
3. 对话区区分三类消息:Agent 消息左对齐(头像 + 纯文本)、用户消息右对齐(黑色气泡)、Agent tool call 左对齐可折叠卡片(折叠一行摘要,展开看参数 JSON 与结果)。
4. 接真实后端:Agent 列表走 `GET /api/v1/agents`;发消息走按 Agent 的 SSE chat 接口,流式渲染 `text_delta / tool_start / tool_end / done / error`。
5. 对话数据(列表、消息、流式状态)只存前端内存,刷新页面即清空,界面明示「内存会话」。
6. 输入区:多行自适应,Enter 发送、Shift+Enter 换行,生成中发送键变「停止」,自动滚底,空对话展示 Agent 名与 3 条可点击示例提问。

### 非目标

- 持久化:不接后端会话存储、不用 localStorage/IndexedDB;刷新恢复、跨设备同步均不做。
- Agent 管理页(CRUD UI):已有设计稿,另行立项;本页全站侧边栏的 Agents / 设置入口只保留既有视觉与激活态切换语义,不在本轮实现其页面与跳转。
- 对话重命名、按标题搜索、消息复制/重新生成/编辑重发、手动「回到底部」按钮。
- Markdown 渲染:Agent 正文按纯文本(`pre-wrap`)显示,代码块/表格渲染后续迭代再议。
- 移动端适配:本轮桌面优先(≥1024px 不破版),窄屏抽屉式列表后续迭代。
- 后端任何改动(含 CORS):开发期用 Vite proxy 转发 `/api`,见 §3。

## 2. 现有契约(实现依据)

| 契约 | 内容 |
|---|---|
| `GET /api/v1/agents` | 返回 `[AgentOut]`,字段 `id / name / system_prompt / is_default`;前端只用 `id / name / is_default` |
| `POST /api/v1/agents/{id}/chat` | 请求体 `{messages: [...]}`(至少 1 条);Agent 不存在直接 404(非 SSE);存在则 SSE 流 |
| SSE 事件 | `text_delta{content}`、`tool_start{id,name,args}`、`tool_end{id,result}`、`done{messages}`、`error{message}` |
| 会话持有方 | 客户端:`done.messages` 是剥掉 system 注入后的纯对话历史,下次请求原样回传(见 `schemas/chat.py` 与 `routes/chat.py`) |
| 工具失败语义 | 工具失败不抛异常,结果是字符串 `'{"error": ...}'`(`agent/loop.py` 的围栏);并行批次 `tool_end` 按完成顺序到达,可能乱序 |
| 后端地址 | `127.0.0.1:8000`(`server/main.py`),无 CORS 中间件 |

## 3. 架构

```mermaid
flowchart LR
    subgraph fe["frontend (React + shadcn, 全部状态在内存)"]
        shell["components/layout/GlobalSidebar<br/>全站侧边栏:Logo / 对话·Agents·设置 / 版本(对话激活)"]
        page["features/chat/ChatPage<br/>持有 conversations 状态 + AbortController 表"]
        sidebar["ConversationSidebar<br/>筛选 Select / 新建 / 列表"]
        msglist["MessageList<br/>用户气泡 / Agent 文本 / ToolCallCard"]
        composer["Composer<br/>多行输入 / 发送·停止"]
        state["lib/chat-state.ts<br/>纯函数: 建会话 / 应用事件 / 派生标题与状态"]
        api["lib/api.ts<br/>fetchAgents / streamChat(SSE 解析)"]
    end
    be_agents["GET /api/v1/agents"]
    be_chat["POST /api/v1/agents/{id}/chat (SSE)"]
    shell --> page
    page --> sidebar
    page --> msglist
    page --> composer
    page --> state
    page --> api
    api -->|"Vite proxy /api → 127.0.0.1:8000"| be_agents
    api --> be_chat
```

要点:

- **单一状态源**:`ChatPage` 用 `useState<Conversation[]>` + `activeId` + `agentFilter` 持有全部状态,不引入状态库(YAGNI);跨会话的 `AbortController` 放 `useRef<Map<string, AbortController>>`,不进渲染状态。
- **逻辑与渲染分离**:事件应用、标题派生、工具状态判定等纯逻辑集中在 `lib/chat-state.ts` 与 `lib/api.ts`,组件只渲染,可直接单测。
- **双份数据各司其职**:`apiMessages` 是发给后端的权威历史(只在 `done` 时更新);`entries` 是界面渲染源(流式期间增量构建)。两者只在 `done` 边界对齐,不互相反推解析。
- **布局复用既有页面**:全站侧边栏与 Agents 列表/新建/详情页(`Q6RxXd` / `gW1kj` / `w7SfV`)的设计稿侧边栏同构(源节点 `nwEi6`),实现为共享 `GlobalSidebar` 组件;对话页上「对话」为白色 pill 激活态,其余页面切到各自 Tab 时激活态随之切换。会话列表是「对话」Tab 下的二级栏,不含品牌行与全站导航。
- **视觉 token**:`frontend/DESIGN.md` 的颜色/圆角映射为 shadcn CSS 变量(白底、发丝线 `#E5E5E5`、黑主按钮、全圆角 pill);字体 Inter / Nunito / JetBrains Mono 沿用设计稿变量。只引入实际用到的 shadcn 组件:Button、Select、ScrollArea、Collapsible、Textarea、Badge、Separator。

### 内存数据模型(`lib/types.ts`)

```ts
type AgentFilter = 'all' | string // 'all' = 全部 Agent
type ToolStatus = 'running' | 'success' | 'error' | 'interrupted'
type Entry =
  | { kind: 'user'; id: string; content: string }
  | { kind: 'assistant'; id: string; content: string }
  | { kind: 'tool'; id: string; /* = 后端 tool_call id */ name: string; args: Record<string, unknown>; result?: string; status: ToolStatus }
  | { kind: 'notice'; id: string; tone: 'error' | 'stopped'; content: string } // 仅展示,不进 apiMessages
interface Conversation {
  id: string // crypto.randomUUID()
  agentId: string
  title: string | null // 首条用户消息(折叠空白后)写入,UI 侧 CSS 截断;未发消息为 null,列表显示「新对话」
  createdAt: number; updatedAt: number // updatedAt 驱动相对时间与列表排序(最近在前)
  apiMessages: unknown[] // done 回传的原始 JSON,原样保存、下次原样发送,前端不解释其内部结构
  entries: Entry[]
  phase: 'idle' | 'streaming' | 'interrupted'
}
```

### SSE 事件 → 状态应用规则(`applyEvent`,纯函数)

| 事件 | 处理 |
|---|---|
| `text_delta` | 追加到当前打开的 assistant entry;无打开的则新建。`tool_start` 后关闭当前 assistant entry(下一轮文本另起一条) |
| `tool_start` | 按到达顺序 push tool entry(`status: 'running'`);并行批次会先连续到达多个 |
| `tool_end` | 按 `id` 匹配已有 tool entry 回填 `result`(乱序到达不重排);`result` 可被 `JSON.parse` 且含 `error` 字段 → `error`,否则 `success` |
| `done` | `apiMessages = messages`,`phase = 'idle'`,刷新 `updatedAt`;`entries` 保持已渲染内容不重建 |
| `error` | `phase = 'interrupted'`;仍为 `running` 的 tool entry 置 `interrupted`;追加 `notice(tone: 'error', message)`,已生成内容全部保留 |
| HTTP 404/422(流开始前) | 同 `error` 路径,notice 内容取响应 `detail`(如 agent 已被删) |
| 用户点「停止」 | `controller.abort()`;本地按中断路径收尾,notice 为 `tone: 'stopped'`,不当作错误 |

中断/停止后 `apiMessages` 仍停在上一个 `done` 快照:后续继续发送时,请求只带该快照 + 新用户消息;中断产生的半截 entries 仅供阅读,不进请求历史。此取舍在 UI 上由 notice 明示。

## 4. 关键流程

### 加载与新建

1. 页面挂载 → `GET /api/v1/agents`:加载中 Select 禁用;失败时左栏显示错误与「重试」;成功后以默认 Agent(`is_default`,无默认时取第一条)自动建一条空对话并选中,右栏呈现空状态(设计稿 `kfsrq`)。自动建会话只执行一次(防 StrictMode 双跑)。
2. 点「新建对话」:归属 Agent 解析为 `agentFilter !== 'all' ? agentFilter : 默认 Agent`;列表无 Agent 时按钮禁用。空对话立即出现在列表(标题「新对话」),示例提问点击即作为首条用户消息直接发送。
3. 切换筛选只过滤列表渲染,不销毁任何会话;正在查看的会话被过滤掉时右栏照常显示,仅列表无高亮项。删除会话(悬停垃圾桶,内存数据不二次确认):若正流式先 abort;删当前会话后选中相邻一条,无剩余则按当前筛选解析 Agent 新建空对话。

### 发送与流式渲染

```mermaid
sequenceDiagram
    actor U as 用户
    participant CP as Composer
    participant P as ChatPage / chat-state
    participant API as lib/api.streamChat
    participant BE as POST /agents/{id}/chat
    U->>CP: Enter 发送
    CP->>P: onSend(text)
    P->>P: append user entry; title/updatedAt 更新; phase=streaming; 建 AbortController
    P->>API: streamChat(agentId, [...apiMessages, {role:user, content}], signal)
    API->>BE: fetch POST (Vite proxy)
    alt Agent 不存在等 HTTP 错误
        BE-->>API: 404 {detail}
        API-->>P: throw → notice(error)
    else SSE 流
        loop 事件帧
            BE-->>API: data: {type: ...}
            API-->>P: SseEvent
            P->>P: applyEvent(entries): 文本追加 / 工具卡 running→success·error
        end
        BE-->>API: data: {type: done, messages}
        API-->>P: done → apiMessages 换快照, phase=idle
    end
    U->>CP: 生成中点「停止」
    CP->>P: onStop → controller.abort() → notice(stopped)
```

- SSE 解析:POST 不能用 `EventSource`;`fetch` + `ReadableStream` 自行按 `\n\n` 切帧、逐帧 `JSON.parse`,缓冲区处理跨 chunk 的半帧。解析与事件应用均有单测覆盖。
- 流式期间切换会话不中断:事件按 `conversationId` 写回对应会话;自动滚底只对当前查看且处于流式/刚发送的会话生效。

## 5. 文件树(c = 新建, m = 修改, d = 删除)

```
frontend/
  package.json                     m  +tailwind/shadcn/lucide 依赖, +"test": "vitest run"
  vite.config.ts                   m  +@tailwindcss/vite 插件, +server.proxy(/api → 127.0.0.1:8000), vitest jsdom 环境
  components.json                  c  shadcn 配置(由 shadcn init 生成)
  src/
    index.css                      m  Tailwind v4 入口 + DESIGN.md token 映射为主题变量(替换模板样式)
    App.tsx                        m  只挂载 ChatPage(替换模板计数器页)
    App.css                        d  模板样式,shadcn 体系下不再需要
    lib/
      utils.ts                     c  cn()(shadcn 生成)
      types.ts                     c  Agent / Conversation / Entry / SseEvent 类型
      api.ts                       c  fetchAgents + streamChat(fetch SSE 解析,支持 AbortSignal)
      api.test.ts                  c  SSE 切帧/跨 chunk 半帧/事件解析测试(每条带意图注释)
      chat-state.ts                c  createConversation / resolveAgentForNew / applyEvent / formatRelativeTime 等纯函数
      chat-state.test.ts           c  事件应用(含并行乱序 tool_end、error 判定、中断)测试(每条带意图注释)
    components/ui/                 c  shadcn 生成,仅 button / select / scroll-area / collapsible / textarea / badge / separator
    features/chat/
      ChatPage.tsx                 c  页面骨架 + 全部状态编排(挂载拉 Agent、发送/停止、筛选/新建/删除)
      ConversationSidebar.tsx      c  二级栏:筛选 Select、新建按钮、列表、内存提示(无品牌行/全站导航)
    components/layout/
      GlobalSidebar.tsx            c  全站侧边栏:Logo、对话/Agents/设置 pill 导航、版本;props 传入 activeTab,对话页传 'chat'
    features/chat/ (续)
      ConversationListItem.tsx     c  列表项:标题 + Agent 徽标 + 相对时间,选中高亮,悬停删除(实例化设计组件 J8yVvO)
      MessageList.tsx              c  右栏消息列(限宽 768 居中):按 kind 分发渲染 + 自动滚底
      ToolCallCard.tsx             c  Collapsible 卡片:图标+工具名+摘要+状态,展开参数/结果 pre 区(实例化设计组件 INNBz)
      Composer.tsx                 c  Textarea 自适应高度 + 发送/停止按钮 + 快捷键提示
      EmptyState.tsx               c  空状态:Agent 头像/名、说明、3 条示例提问(点击即发送)
```

后端零改动;`frontend/designs/agent-website.pen` 为已批准设计稿,实现阶段只读对照。

## 6. UI 规格(与设计稿对齐)

- 布局:整页 `h-dvh` 横向 flex,溢出隐藏,三区并列。全站侧边栏固定 240px:`surface-soft` 底,内边距 20/16,自上而下 Logo 行(bot 图标 +「Agent 平台」)、pill 导航(对话 / Agents / 设置)、弹性空白、底部版本文案(`agt v0.1 · local`,mono 12px);对话页上「对话」为白底 pill + 黑字 600,其余两项灰字。整页底层为 `surface-soft`(与既有页面根节点一致),使白色面板的圆角缺口透出灰色。会话列表栏固定 300px、`$canvas` 白底、左上/左下圆角 16px(与 Agent 详情页 Body `mjsSz` 同规则:[16,0,0,16])、右发丝线,自上而下:「当前 Agent」标签、筛选 Select(`surface-soft` 药丸底)、新建按钮、列表标题行、列表(弹性高度)、分隔线 + 内存提示(已无品牌行与底部全站导航)。注意:会话列表栏不得与全站侧边栏同底色,否则左圆角被吃掉、看不出来。对话区余下宽度(1440 下约 900px)同为白底,与会话列表栏构成一整块白色主面板、仅以右发丝线分隔,纵向 flex(顶栏 56px → 消息滚动区 → 输入区吸附底部),消息列仍限宽 768px 居中。
- 顶栏:当前对话 Agent 头像(黑色圆形 bot) + 名称 + 状态文案,右侧「内存会话」徽标;生成中状态文案变「正在生成」。
- 用户气泡:右对齐,黑底白字,最大宽 75%,圆角 16(右下 4);Agent 文本:左对齐带 28px 头像,正文 14px/1.6,占满消息列宽;ToolCallCard:左对齐浅灰卡片,头部一行(工具图标、mono 工具名、单行摘要、状态图标+文案、chevron),展开区依次「参数」JSON 与「结果」文本,各自白底 `pre` 且限高滚动。状态色:成功绿、失败红、运行中 spinner、已中断灰。
- 列表项:标题单行截断,徽标为 Agent 名,相对时间格式:刚刚 / N 分钟前 / N 小时前 / 昨天 / N 天前 / 日期;按 `updatedAt` 倒序。白底上的选中项用 `surface-soft` 填充(其内徽标转白底),未选中项透明底。
- 输入框:圆角 16 白底描边容器,占位文案「给{Agent 名}发送消息…」;空文本时发送禁用;流式中主按钮切为「停止」。

## 7. 验收标准

1. `pnpm build`、`pnpm lint`、`pnpm test` 全绿;后端 `backend/server/tests/` 现有 pytest 全绿(未改后端,防契约回归)。每个新增测试函数上方有一行意图注释(guardrail must 在前端的对应落地)。
2. 后端已启动时打开页面:左栏 Select 含「全部 Agent」+ 后端返回的全部 Agent;切换筛选,列表只剩该 Agent 的会话;选「全部」新建归默认 Agent,选具体 Agent 新建归属正确(看列表项徽标)。
3. 发送一条会触发工具的问题:用户气泡在右,Agent 文本逐字流式出现在左,tool call 卡片经历 运行中 → 成功,展开能看到参数 JSON 与结果;一条必失败的工具(如读不存在的文件)卡片显示失败(红)。
4. 并行工具场景:多张卡片按 `tool_start` 顺序排列,各自按 `tool_end` 独立落状态,不串行不错位。
5. 生成中点「停止」:流立即停,已生成文本保留,出现「已停止」notice,运行中卡片变已中断;随后可继续发送且上下文以最后 `done` 快照为准。
6. 构造后端错误(如停掉后端再发送):出现错误 notice 而非白屏/静默,已生成内容保留。
7. 删除:悬停出现垃圾桶,点击删除生效;删当前会话自动落到相邻会话;刷新页面后所有对话清空,且全程无 localStorage/IndexedDB 写入。
8. 空状态与设计稿一致:Agent 名、3 条示例提问,点击任意一条直接发出并开始流式回复。
9. 在 1440×1024 与 1280 宽下对照设计稿三屏(主屏/空状态/筛选展开)无明显偏差:三区列宽 240/300/余宽、限宽 768 消息列、颜色与圆角一致;会话列表栏左上/左下 16px 圆角在灰色全站侧栏旁清晰可见(透出底层灰色,与 `mjsSz` 同规则,不得与侧边栏同底色);且对话三屏与既有 Agents 三屏并排时全站侧边栏外观一致,仅激活 Tab 不同(对话页激活「对话」)。

## 8. 风险点

| 风险 | 缓解 |
|---|---|
| SSE 帧被网络 chunk 切断,半帧 JSON 解析失败 | `api.ts` 用文本缓冲区只消费完整帧;跨 chunk 半帧场景有单测 |
| 并行 `tool_end` 乱序导致卡片错位 | 按后端 tool_call `id` 回填、按 `tool_start` 顺序建卡;乱序用例单测覆盖 |
| 工具失败藏在字符串结果里,没有状态码 | 统一在 `applyEvent` 做 `{"error": ...}` 判定;非 JSON 结果一律按成功,文档已明示此取舍 |
| 中断后展示内容与请求历史不一致(半截回复不进历史) | `apiMessages` 只认 `done` 快照;notice 向用户明示已中断,避免「以为模型记得」 |
| 切换/删除正在流式的会话导致状态写串 | 事件携带 `conversationId` 定向写回;删除前先 abort 并清 controller |
| Agent 在会话期间被外部删除,发送得到 404 | 流开始前 HTTP 错误走 notice 路径显示 `detail`,不吞错 |
| 前端从零搭 Tailwind v4 + shadcn 与既有 Vite 模板冲突 | 一次性替换 `index.css`、删 `App.css`,以 `pnpm build` 绿为准;只装用到的组件,不整库搬运 |
| 自动滚底在用户上翻阅读时抢滚动 | 仅流式中/刚发送时滚底(本轮取舍);手动回底按钮列入后续迭代 |
| StrictMode 开发下挂载副作用双跑(重复拉取/重复建空会话) | 拉取幂等;自动建空会话用 ref 一次性守卫,生产构建无此问题 |
