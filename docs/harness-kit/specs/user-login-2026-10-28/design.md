# 用户登录功能设计(JWT + Redis 会话白名单)

- 日期:2026-10-28
- 状态:已批准(brainstorm 对齐:白名单方案 + 单一 `server/auth/` 概念包 + 登录页内注册模式;Pencil 设计稿已确认)
- 设计稿:`frontend/designs/agent-website.pen` ——「登录页」(`K2EuEx`)、可复用组件「User Row」(`I4oHD`)、hover 态组件「右侧退出」(`Zv67l`,选定)与「头像即退出」(`tP4pI`,备选);6 个页面侧边栏均已挂 User Row 实例(`RZZI5` / `V9J6IL` / `zLqLQ` / `KxIOr` / `RAWbA` / `CM1PE`)、「登录页 · 注册态」(`qqS5j`)
- 关联 guardrail:`docs/llmwiki/guardrails/general-test-required.md`(must:行为改动附带带意图注释的测试)、`backend-logic-placement.md`(should:不设 services 目录,依赖单向 `api → auth → db`)
- 关联 spec:`chat-frontend-2026-10-28`(现有前端壳、`lib/api.ts` 与 Vite proxy 约定,本 spec 在其上叠加鉴权)

## 1. 目标 / 非目标

### 目标

1. 后端新增用户登录:`POST /api/v1/auth/login` / `POST /api/v1/auth/logout` / `GET /api/v1/auth/me`。JWT 载荷 `{sub, exp, jti}`,HS256,TTL 2 小时。
2. 会话白名单:Redis key `jwt:session:<jti>`,value 为 `user_id`,`EX = token TTL`。登录写入、每请求校验、登出删除;key 的 TTL 即会话寿命。**服务端对会话有完全控制权**(可即时作废)。
3. 既有 agents / chat 路由全部改为受保护:未带或无效 token 一律 401。
4. 前端落地登录页(设计稿 `K2EuEx`):居中 360px 列、两个 pill 输入框、黑色 pill 登录按钮、红色错误行(401 场景)、mono 版本页脚;未登录时整页替换应用壳。
5. 前端侧边栏左下角用户区(组件 `I4oHD` 实例):头像(首字母)+ 用户名;hover 按「Hover A」(`Zv67l`)展示红色「退出登录」,点击登出。
6. 注册:登录页底部「没有账号?注册」切换注册模式(多「确认密码」输入框);`POST /api/v1/auth/register` 建用户并**自动登录**(注册即签发+grant,返回结构与 login 一致)。首个用户同样走页面注册,不需要 CLI。

### 非目标

- 找回密码 / 邮箱验证 / 邀请码 / 注册审批 / 多用户管理 UI:不做。注册只有用户名+密码最小形态,开放注册(本地工具语义)。
- Refresh token、记住我、登录限流、密码策略:不做(TTL 到期重新登录)。
- 多设备会话管理、踢下线、全端登出:白名单天然支持,但本轮不做按 user 反查索引(YAGNI)。
- HTTPS / CORS:开发期沿用 Vite proxy 同源转发,不新增中间件。
- Redis 高可用:单实例即可;AOF 持久化为部署选项,不进代码。

## 2. 关键决策记录

| 决策 | 取值 | 理由 / 备注 |
|---|---|---|
| 会话失效机制 | **白名单**(非黑名单) | 登出即时生效;将来可踢线/封号;代价是 Redis 为硬依赖、清空即全员登出(可接受) |
| token 传递 | `Authorization: Bearer <jwt>` + 前端 `localStorage` | 与现有 fetch/SSE 客户端改动最小;XSS 风险为本轮接受的取舍,后续可升级 HttpOnly cookie(见 §7) |
| JWT 库 / 哈希 | PyJWT / passlib[bcrypt] | 标准件;bcrypt cost 用默认 |
| Redis 客户端 | `redis` 官方库 async API | `redis.asyncio.from_url(settings.redis_url)` |
| Redis 故障语义 | **fail closed**,但区分状态:校验期 Redis 异常 → 503;token 无效/不在白名单 → 401 | 挂了宁可拒绝服务,绝不放行 |
| 密码哈希落点 | `server/auth/password.py` | 领域规则住 `auth` 包,不散落 db/api |
| 注册形态 | 登录页内模式切换,注册即自动登录 | 不新增独立页面;register 成功直接走 login 的签发+grant,返回同一 `TokenOut`,避免「注册成功但登录失败」中间态 |
| 注册校验 | username 3-64 字符且唯一,密码 ≥ 8 字符 | `RegisterIn` 硬校验,不符 422;「确认密码」仅前端校验,不进后端 schema |
| 测试替身 | `SessionStore` 为轻量类,conftest 提供内存 Fake 注入 `app.state.sessions` | 与既有 `session_factory` 注入模式一致,测试不依赖真 Redis |

## 3. 架构

```mermaid
flowchart LR
    subgraph fe["frontend (React, 无路由库)"]
        gate["App.tsx 鉴权门<br/>无 token → LoginPage / 有 token → 应用壳"]
        login["features/login/LoginPage<br/>登录/注册模式切换 · K2EuEx + qqS5j"]
        userrow["layout/UserRow<br/>默认态 I4oHD / hover 退出 Zv67l"]
        auth["lib/auth.ts<br/>token 存取 + login/logout/me + authedFetch"]
        api["lib/api.ts<br/>Agent/SSE 客户端,改走 authedFetch"]
    end
    subgraph be["backend/server"]
        routes["api/routes/auth.py<br/>register / login / logout / me(纯协议)"]
        deps["api/deps.py<br/>get_current_user:验签→查白名单→载入用户"]
        authpkg["auth/jwt.py 签发·验签<br/>auth/sessions.py 白名单 grant/is_active/revoke<br/>auth/password.py hash/verify"]
        dbu["db/users.py<br/>user store(唯一碰 SQL)"]
    end
    redis[("Redis<br/>jwt:session:&lt;jti&gt; = user_id, EX 7200")]
    db[("SQLite<br/>users 表")]

    gate --> login
    gate --> userrow
    login --> auth
    auth --> routes
    api --> deps
    routes --> authpkg
    deps --> authpkg
    deps --> dbu
    authpkg --> redis
    dbu --> db
```

要点:

- **分层遵守 guardrail**:`api/` 只做协议(parse → 调用 → 组装);JWT/白名单/密码规则全部住 `auth/`;SQL 只在 `db/users.py`。依赖单向 `api → auth → db`。不建 `services/`、不建空壳 `users/` 包(当前用户领域只有「认证」一个场景,注册逻辑同样住 `auth`)。
- **可注入性沿用现有模式**:`create_app` 新增可选参数 `sessions_store`;默认由 `settings.redis_url` 构建 `RedisSessionStore`;测试注入 Fake。`Settings` 新增 `jwt_secret`、`redis_url`、`token_ttl_secs`(7200),启动缺 `JWT_SECRET` / `REDIS_URL` 时与 `OPENAI_API_KEY` 同样 fail-fast。
- **前端鉴权门**:App.tsx 顶层三态 `checking → login → app`(有 token 先调 `/auth/me` 验真);不引入路由库,条件渲染即够。

### 白名单语义(`auth/sessions.py`)

```python
class RedisSessionStore:            # 接口三方法,测试以内存 Fake 等价替换
    async def grant(jti, user_id, ttl)      # SET jwt:session:<jti> <user_id> EX ttl
    async def is_active(jti) -> bool       # EXISTS;Redis 异常向上抛,由 deps 转 503
    async def revoke(jti)                  # DEL
```

`exp` 仍参与验签(纵深防御):token 解析失败 / 过期 / 不在白名单 → 401;Redis 连接异常 → 503。白名单是唯一权威,Redis 清空 = 全员登出,属预期行为。

## 4. 关键流程

### 注册(自动登录)

```mermaid
sequenceDiagram
    actor U as 用户
    participant FE as LoginPage(注册模式)
    participant API as api/routes/auth
    participant DB as db/users
    U->>FE: 填用户名/密码/确认密码
    FE->>FE: 前端校验(两次一致、长度),不过不发请求
    FE->>API: POST /auth/register {username, password}
    API->>DB: get_by_username 查重
    alt 用户名已存在
        API-->>FE: 409 {detail: 用户名已存在} → 红色错误行
    else 通过
        API->>DB: create(password_hash=hash_password(...))
        API->>API: 复用 login 签发路径:issue + grant(jti)
        API-->>FE: 200 {access_token, user} → 自动登录进应用壳
    end
```

### 登录 / 每请求校验 / 登出

```mermaid
sequenceDiagram
    actor U as 用户
    participant FE as 前端
    participant API as api/routes·deps
    participant AUTH as auth/jwt·sessions
    participant R as Redis
    participant DB as db/users

    U->>FE: 输入用户名密码, 点登录
    FE->>API: POST /auth/login {username, password}
    API->>DB: get_by_username
    API->>AUTH: verify_password
    alt 凭证错误
        API-->>FE: 401 {detail: 用户名或密码错误} → 红色错误行
    else 正确
        AUTH->>AUTH: 签发 JWT {sub, exp, jti}
        AUTH->>R: grant(jti, user_id, 7200)
        API-->>FE: 200 {access_token, user}
        FE->>FE: localStorage 存 token, 渲染应用壳
    end

    Note over FE,DB: 之后每个 API 请求
    FE->>API: Authorization: Bearer <jwt>
    API->>AUTH: 验签+exp → is_active(jti)
    AUTH->>R: EXISTS jwt:session:<jti>
    alt 不在白名单/过期/坏签名
        API-->>FE: 401 → 前端清 token 回登录页
    else Redis 异常
        API-->>FE: 503(不静默放行)
    else 有效
        API->>DB: 载入 user → 放行
    end

    U->>FE: hover 用户区, 点「退出登录」
    FE->>API: POST /auth/logout(带 Bearer)
    API->>AUTH: 解析 jti → revoke(jti)
    AUTH->>R: DEL jwt:session:<jti>
    API-->>FE: 204
    FE->>FE: 清 token → 登录页;旧 token 再用即 401
```

边界行为:

- SSE chat 流进行中 token 被登出/过期:**已建立的流不中断**(连接建立时已通过校验),下一次请求才 401。本轮接受此语义。
- 前端统一 401 处理:`authedFetch` 收到 401 → 清 token + 触发回登录页回调;`/auth/login` 自身的 401 不触发(避免误清输入)。
- `logout` 不带/带无效 token 一律返回 204(幂等,不泄露会话状态)。
- 注册请求内部直接签发(不重定向登录):查重通过 → `create(hash_password(...))` → 复用 login 的签发+grant,单请求完成。

## 5. 文件树(c = 新建, m = 修改)

```
backend/
  pyproject.toml                       m  +pyjwt +redis(官方库,含 async) +passlib[bcrypt]
  server/
    settings.py                        m  +jwt_secret +redis_url +token_ttl_secs(缺 env fail-fast)
    auth/
      __init__.py                      c
      jwt.py                           c  issue(user_id) → jwt;parse(token) → {sub, jti, exp};验签/过期抛 auth 错误类型
      sessions.py                      c  SessionStore 三方法 + RedisSessionStore(from_url 构建)
      password.py                      c  hash_password / verify_password(bcrypt)
    api/
      app.py                           m  +auth router;app.state.sessions;create_app +sessions_store 可注入
      deps.py                          m  +get_current_user(Bearer→验签→白名单→db 载入;401/503 区分)
      routes/auth.py                   c  POST register / login / logout + GET me(纯协议层)
      routes/agents.py                 m  +Depends(get_current_user)
      routes/chat.py                   m  +Depends(get_current_user)
      schemas/auth.py                  c  RegisterIn / LoginIn / TokenOut / UserOut
    db/
      models.py                        m  +User(id String(36) 主键 / username 唯一 / password_hash / created_at,风格同 Agent)
      users.py                         c  get_by_username / create(唯一碰 SQL)
    tests/
      conftest.py                      m  _fake_env +JWT_SECRET/REDIS_URL;+FakeSessionStore fixture;+user fixture(hash 一个已知密码)
      test_auth_jwt.py                c  签发→解析、坏签名、过期(意图注释逐条)
      test_auth_password.py            c  hash 可验证 / 错误密码拒 / 相同密码盐不同
      test_db_users.py                 c  create + 唯一用户名冲突 + get_by_username
      test_api_auth.py                 c  注册成败(重复用户名 409、弱口令 422)/ 登录成败 / me / 登出后旧 token 401 / Redis 异常→503(Fake 抛错模拟)/ 无 token 访问 agents → 401

frontend/
  src/
    App.tsx                            m  三态鉴权门:checking(调 me 验 token)→ LoginPage | 现有 Tab 壳
    lib/
      auth.ts                          c  token 存取(localStorage)/ register / login / logout / fetchMe / authedFetch(Bearer + 统一 401 回调)
      auth.test.ts                      c  token 存取、401 触发回调、login/register 的 401·409 不触发(意图注释)
      api.ts                           m  fetchAgents/streamChat 走 authedFetch;类型错信息不变
      types.ts                         m  +User / LoginResponse
    features/login/
      LoginPage.tsx                    c  登录/注册双模式(设计稿 K2EuEx + qqS5j):360px 居中列 / pill 输入(注册多「确认密码」)/ 黑 pill 按钮 / 红错误行 / 底部模式切换链接 / mono 页脚;确认密码仅前端校验
    components/layout/
      UserRow.tsx                      c  默认态(I4oHD)→ hover 退出态(Zv67l):CSS group-hover 切换;props: user, onLogout
      GlobalSidebar.tsx               m  +props user/onLogout;Spacer 与版本行之间挂 UserRow
```

设计稿 `agent-website.pen` 为已批准视觉基线,实现阶段只读对照,不再改稿。

## 6. 验收标准

1. `uv run pytest`(backend)与 `pnpm build` / `pnpm lint` / `pnpm test`(frontend)全绿;每个新增测试函数上方有一行意图注释(guardrail must)。
2. 注册+登录端到端:注册模式建新用户,成功即自动登录进应用壳;错误凭证登录 → 红色「用户名或密码错误」且输入保留;登录成功 → 侧边栏左下角显示头像+用户名。
3. 未登录直接调 `GET /api/v1/agents` → 401;登录后正常;伪造/过期/已登出 token → 401。
4. hover 用户区出现红色「退出登录」(Hover A 形态),点击后:token 撤销、回登录页;浏览器里残留的旧 token 再调任何 API 均 401(白名单生效,非仅前端删 token)。
5. 停掉 Redis 后携带合法 token 请求 → 503(非 401、非放行);重启 Redis 后自动恢复(白名单已清,需重新登录,符合预期)。
6. 登录/注册页与用户区在 1440×1024 下与设计稿(`K2EuEx` / `qqS5j` / `I4oHD` / `Zv67l`)对照无偏差;6 个页面侧边栏用户区一致。
7. 现有对话/Agents 功能回归:登录后 Agent 列表、SSE 对话、Agent CRUD 行为不变。
8. 注册链路:登录页点「没有账号?注册」切到注册模式,出现「确认密码」框;两次密码不一致或密码不足 8 位时按钮禁用、不发请求;重复用户名 → 红色「用户名已存在」;注册态与设计稿(`qqS5j`)对照无偏差。

## 7. 风险点

| 风险 | 缓解 |
|---|---|
| Redis 单点:挂了全员无法使用;清空即全员登出 | 白名单方案已知代价,fail closed + 503 明示;重启重新登录可接受 |
| localStorage 存 token 有 XSS 暴露面 | 本轮接受(本地工具、无第三方脚本);升级路径:改 HttpOnly cookie + CSRF token,接口层只需换 `deps` 取 token 来源 |
| SSE 流中途登出仍继续到自然结束 | 连接建立时已校验,属一致语义;下一请求 401;文档明示 |
| bcrypt/passlib 版本兼容(cost 变动导致旧哈希拒验) | passlib CryptContext 固定 bcrypt 算法与 cost,存库即兼容;测试覆盖 hash→verify 往返 |
| JWT_SECRET 弱值/泄露 = 全量伪造 | 启动强制要求 env;文档提示随机生成;泄露处置 = 换 secret(全员登出,白名单下立即生效) |
| 既有测试(agents/chat)因新增 401 保护而红 | conftest 统一注入 Fake 会话 + 预置登录用户 fixture,既有测试改造为「已登录」语境,断言主体不变 |
| 前端 checking 态闪烁(每次刷新先 LoginPage 再跳壳) | checking 态渲染空底色而非登录页,me 返回后才切 |
| 开放注册:任何能连到后端的人都可建号 | 本地工具语义,可接受;若未来暴露公网,再加邀请码/env 开关(本轮 YAGNI) |
| 弱口令注册 | `RegisterIn` 硬校验密码 ≥ 8 字符、username 3-64,不符 422;不引入强度策略 |
