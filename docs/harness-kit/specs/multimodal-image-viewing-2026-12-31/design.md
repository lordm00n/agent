# 多模态与图片查看能力（用户粘图 + `view_image` + GIF 抽帧）

日期：2026-12-31 ｜ 状态：设计稿，待评审

**底层统一用“对象存储 + 轻量引用”存图，上层按当前模型是否支持视觉自动分流：视觉模型直吃 `image_url`，纯文本模型经 `view_image` 按需转述，GIF 统一拆成带时间戳的静态关键帧。**

## 1. 目标与非目标

### 目标
1. **模型能力声明**：在 `ModelConfig` 增加 `input_modalities`（默认 `("text",)`，支持视觉的模型声明 `("text", "image")`），并支持可选的全局 `llm.vision_model` 作为纯文本模型的看图兜底。
2. **统一图片附件模型**：用户粘贴图片与工具提取图片共用一套不可变 S3 存储（`attachments/{id}.{ext}`，生产仅存 S3，未配置 S3 时上传接口显式返回 503，对齐 `skills` / `AGENTS.md`）；`messages` 表仅保存轻量引用（`attachments` JSON 列），绝不将 base64 落入 MySQL `TEXT`、Redis Stream 或 OTel Span。图片仅由宿主侧后端（`OpenAIClient` / `view_image`）读取，不进入沙箱 `/workspace`。
3. **按模型能力双轨投影**：
   - 支持 `image` 的模型：发请求前按引用读图并编码为 `data:image/...;base64,...` 放进 `image_url`（配合进程内有界 LRU 缓存与历史图片保留上限）；工具产出的图片在 wire 层按 `pi` 模式紧跟一条合成 `role: "user"` 透传，不落库为真实用户消息。
   - 不支持 `image` 的模型：历史图片投影为确定性占位文本（含 `attachment_id`，不破坏 KV Cache、不触发 400）；模型按需调用 `view_image`（内部请求 `vision_model`）获得文字结论。
4. **`view_image` 工具与 GIF 关键帧**：提供互斥三参 `path` / `url` / `attachment_id`（恰好传一）覆盖工作区、公开图片/GIF URL 与用户附件；GIF 用 `Pillow` 逐帧 RGBA 合成并去重抽取 4–8 张带时间戳的静态关键帧（支持局部时间区间精抽）；`web_fetch` 遇 `image/*` 拒绝时提示切换 `view_image`。
5. **前端聊天框粘贴图片与工具读图回显**：支持粘贴/选择图片上传拿 `attachment_id`、发送前预览、随 `POST /api/v1/agents/{id}/runs` 绑定到同一条 `user` 消息并在消息列表渲染缩略图；`view_image` 的 `ToolCallCard` 默认折叠、展开时渲染模型实际查看的图片或带时间戳的 GIF 关键帧缩略图。

### 非目标
- **不做 PDF / 视频 / 音频原生多模态协议与专用解析工具**：跨厂商协议碎片化严重，本期以单帧静态光栅图（PNG/JPEG/WebP）为唯一原生视觉输入，PDF/视频解析留待后续作为前置帧提取工具接入。
- **不改写不可变历史、不在线删除 S3 附件、不运行期 `ALTER TABLE`**：沿用本仓只追加对象存储与发布前手工 DDL 约束；超限旧图仅在请求投影期省略为占位符。
- **不做“每轮请求动态调视觉模型盲转写历史图”**：避免多轮对话重复计费与破坏 KV Cache；纯文本模型统一经 `view_image` 带具体问题按需查看。
- **不做模型生图（assistant 图片输出）、图片编辑，也不把用户粘图同步进沙箱 `/workspace`**（本期仅支持宿主侧看图；若后续需要沙箱 Python 脚本直接处理用户粘图，再复用 `skills` 运行前同步机制按需只读挂载到 `/workspace/.attachments/`）。

## 2. 系统架构与边界

```mermaid
flowchart TB
    subgraph fe["前端 (frontend/src/features/chat)"]
        COMP["Composer 粘贴/选图"] -->|"POST /api/v1/attachments/images"| API
        COMP -->|"POST /api/v1/agents/{id}/runs<br/>{content, attachment_ids}"| API
        ML["MessageList 缩略图渲染"]
    end

    subgraph be["后端 (backend/server)"]
        API["api/routes/{attachments,sessions}.py"]
        ATT["attachments/store.py<br/>校验 · Pillow 缩放/GIF 合成抽帧<br/>不可变落盘 + 有界 LRU 缓存"]
        VIEW["tools/view_image.py<br/>path | url | attachment_id (互斥)"]
        FETCH["tools/web_fetch.py<br/>image/* 报错提示切 view_image"]
        LOOP["agent/loop.py + run_context.py<br/>tool 附件随 tool 消息落库"]
        LLM["llm/openai_client.py<br/>按 input_modalities 投影 wire"]
        API --> ATT
        VIEW --> ATT
        LOOP --> VIEW
        LOOP --> FETCH
        LOOP --> LLM
        LLM --> ATT
    end

    subgraph store["存储与外部模型"]
        MYSQL[("MySQL<br/>messages.attachments JSON<br/>attachments 归属表")]
        S3[("S3 对象存储 (唯一真源)<br/>attachments/{id}.{ext}")]
        VLM["主模型 (支持 image)<br/>user / 合成 user image_url"]
        TXT["纯文本主模型 + 可选 vision_model<br/>占位文本 + view_image 文本结论"]
    end

    ATT --> S3
    API --> MYSQL
    LLM -->|"含 image 模态"| VLM
    LLM -->|"仅 text 模态"| TXT
    VIEW -.->|"仅主模型无 image 模态时"| TXT
```

### 关键设计决策

| 主题 | 约定 |
|---|---|
| **配置模型能力** | `[llm.models."<id>"]` 新增 `input_modalities = ["text", "image"]`（缺省 `["text"]`）；`[llm]` 新增可选 `vision_model = "<model_id>"`（须指向已声明 `image` 模态的模型）。 |
| **入库规范化** | 静态图接受 PNG/JPEG/WebP，入库时一次性校验魔数/字节上限（如 10MB）、转 8-bit sRGB/sRGBA、长边缩至 ≤ 1280px 并存为不可变对象（通常 100–300KB）；避免后续每轮重算。 |
| **GIF 处理** | 严禁将原始 `.gif` 直接发给 `image_url`（多数 VLM 只看第 1 帧）。统一用 `Pillow` 逐帧 `RGBA` 完整合成 → 64×64 灰度帧差去重 → 按变化优先 + 均匀兜底抽 4–8 帧（支持 `start_sec`/`end_sec`/`max_frames` 局部精抽），分帧发送并附 `Frame k/N (t=X.Xs)` 标签，不拼模糊网格图。 |
| **安全边界** | `view_image` 三参互斥校验：`path` 走 `workspace.resolve()` 围栏；`url` 走 `validate_public_url()`（SSRF + `blocked_urls` + 流式 10MB 上限）；`attachment_id` 校验归属当前 `session_id` 与 `user_id`，防跨会话越权。 |
| **上下文预算与压缩** | 单次请求仅将最新 `MAX_INLINE_IMAGES`（默认 8）张图片投影为真实 `image_url`，更老图片自动降级为 `[Image omitted: id=...]`；`compaction.estimate_message` 为每张在窗图片加固定估算 token（如 1000 tokens）；`telemetry` 导出前剥离 `data:image/...;base64,...` 为 `"[image]"`。 |
| **工具读图回显与鉴权** | 无论主模型是否支持视觉，`view_image` 均将规范化静态图/关键帧落 S3 并挂到 `role="tool"` 的 `attachments`（`ToolEndEvent` 同步携带该轻量引用，无 base64）；前端 `ToolCallCard` 展开态复用缩略图与灯箱组件，统一经现有 `apiFetch`（Bearer JWT）拉取 `GET /api/v1/attachments/{id}` 转 `ObjectURL` 并按 `id` 缓存。 |

## 3. 模型配置契约

### 3.1 后端 `backend/config.toml`（对应 `settings.py`）

```toml
[llm]
default_model = "gpt-4o-mini"
# 可选：主模型仅支持文本时供 view_image 兜底识图；必须指向下方含 "image" 模态的模型 ID
vision_model = "gpt-4o-mini"

[llm.models."gpt-4o-mini"]
provider = "openai"
context_window = 128000
# 可选：声明输入模态，缺省 ["text"]；仅允许 "text" / "image" 且必须包含 "text"
input_modalities = ["text", "image"]

[llm.models."deepseek-reasoner"]
provider = "deepseek"
context_window = 128000
# 缺省 ["text"]：历史图片投影为占位文本，通过 view_image 调 vision_model 看图
```

- **启动期校验**：`vision_model` 非空时必须在 `[llm.models]` 中存在且其 `input_modalities` 包含 `"image"`，否则启动 fail-fast。
- **离线评测 `backend/evals/.env`**：新增可选 `EVAL_MODEL_INPUT_MODALITIES=text,image`（默认 `text`）与 `EVAL_VISION_MODEL=`，与生产共用同一套 `Settings` 解析逻辑。
- **`GET /api/v1/models`**：额外返回 `input_modalities: string[]`，前端据此决定是否提示纯文本模型将通过视觉工具识图。

## 4. 数据库 DDL 与索引依据

沿用本仓命名与存储约定（`VARCHAR(36)` 主键、无跨表物理外键、`DATETIME DEFAULT CURRENT_TIMESTAMP`、禁止运行期 `ALTER TABLE`；以下 DDL 由发布前手工执行）。

```sql
-- 1) 新建图片附件元数据表（仅存不可变 S3 引用与归属，不存二进制/base64）
CREATE TABLE attachments (
    id          VARCHAR(36)       NOT NULL COMMENT '附件 UUID',
    user_id     VARCHAR(36)       NOT NULL COMMENT '上传/所属用户 ID',
    session_id  VARCHAR(36)       NULL DEFAULT NULL COMMENT '绑定会话 ID；发送前草稿为 NULL，建 Run 时原子绑定',
    source      VARCHAR(16)       NOT NULL COMMENT '来源：upload（用户粘图）| tool（view_image 提取）',
    storage_key VARCHAR(512)      NOT NULL COMMENT '不可变 S3 对象键（attachments/{id}.{ext}）',
    media_type  VARCHAR(32)       NOT NULL COMMENT '规范化后静态光栅类型：image/png|image/jpeg|image/webp',
    byte_size   INT UNSIGNED      NOT NULL COMMENT '规范化对象字节数',
    width       SMALLINT UNSIGNED NOT NULL COMMENT '规范化宽度（px）',
    height      SMALLINT UNSIGNED NOT NULL COMMENT '规范化高度（px）',
    sha256      CHAR(64)          NOT NULL COMMENT '规范化字节 SHA-256 摘要',
    created_at  DATETIME          NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_attachments_storage_key (storage_key),
    KEY idx_attachments_session_created (session_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='图片附件元数据与归属表（只追加，仅首轮绑定一次 session_id）';

-- 2) messages 表追加可空 JSON 列（尾部追加可空列，MySQL 8.0 支持 ALGORITHM=INSTANT 无锁秒级完成）
ALTER TABLE messages
    ADD COLUMN attachments JSON NULL DEFAULT NULL COMMENT '轻量图片引用数组 [{id,storage_key,media_type,width,height,label?}]',
    ALGORITHM=INSTANT;
```

- **索引依据**：
  - `PRIMARY KEY (id)`：服务 `GET /api/v1/attachments/{id}`、`view_image(attachment_id=...)` 与 `start_run` 按 `id IN (...)` 校验归属。
  - `uq_attachments_storage_key (storage_key)`：库层保证 S3 对象键唯一性。
  - `idx_attachments_session_created (session_id, created_at)`：一索两用——服务删会话级联清理（`WHERE session_id = ?`）以及离线 GC 清理未绑定孤儿草稿（`WHERE session_id IS NULL AND created_at < ?`）；无按 `user_id` 或 `source` 全量列举查询，不建冗余索引。
- **并发与取舍**：
  - 草稿绑定走原子 CAS：`UPDATE attachments SET session_id = :sid WHERE id IN (...) AND user_id = :uid AND session_id IS NULL`（在 `session_write` 事务内执行并校验 `rowcount`，防止同一草稿并发绑到两个会话）；除此之外行不可变，故不设 `version`/`updated_at`。
  - `messages.attachments` 仅保存轻量引用快照（无图消息为 `NULL`），避免每次读会话历史额外 JOIN `attachments` 表；删会话只删 DB 元数据行，S3 对象按只追加策略留待离线延迟 GC。

## 5. 核心时序

### 5.1 用户粘图与 `view_image` 双轨执行

```mermaid
sequenceDiagram
    participant U as 用户 / 前端
    participant API as FastAPI 路由
    participant ATT as AttachmentStore + S3
    participant AG as Agent Loop / view_image
    participant LLM as OpenAIClient (wire 投影)

    rect rgb(240, 246, 255)
        Note over U,ATT: 路径 A：用户聊天框粘贴图片
        U->>API: POST /api/v1/attachments/images (multipart)
        API->>ATT: 校验格式/大小 → Pillow 规范化缩放 → 写 S3
        ATT-->>U: {attachment_id, width, height, media_type, preview_url}
        U->>API: POST /api/v1/agents/{id}/runs {content, attachment_ids}
        API->>AG: 校验归属后随同一条 role="user" 消息落库 attachments JSON
    end

    rect rgb(245, 250, 242)
        Note over AG,LLM: 路径 B：推理中查看图片 / GIF (view_image)
        AG->>ATT: view_image(path | url | attachment_id, prompt, time_range?)
        ATT-->>AG: 静态图 1 帧 或 GIF 合成去重 4–8 关键帧 (写入附件引用)
        alt 当前主模型支持 image 模态
            AG->>AG: role="tool" 存文本摘要 + attachments 引用 (不落假 user 消息)
            AG->>LLM: stream(messages)
            LLM->>ATT: LRU 命中 / 并发读 S3 → base64
            LLM-->>LLM: wire 中在 role="tool" 后紧跟合成 role="user" + image_url
        else 当前主模型仅支持 text 模态
            AG->>LLM: 仅当配置 vision_model 时，单轮 role="user" 多模态调用 vision_model
            LLM-->>AG: 返回文字识别结果 → 写入 role="tool" 文本内容
        end
    end
```

## 6. 拟变更文件树

按两阶段推进，Phase 1 先打通后端与 Agent/评测看图闭环，Phase 2 补全聊天框粘贴上传与展示：

```text
backend/server/
├── settings.py                          # 修改：ModelConfig.input_modalities、llm.vision_model
├── config.example.toml                  # 修改：补充 input_modalities 与 vision_model 示例
├── db/
│   ├── models.py                        # 修改：Message.attachments JSON；新增 Attachment 表
│   ├── attachments.py                   # 新增：附件元数据存取与 session/user 归属校验
│   └── messages.py                      # 修改：_to_row / message_to_dict 透传 attachments
├── attachments/
│   ├── __init__.py                      # 新增
│   ├── image_ops.py                     # 新增：Pillow 魔数校验、缩放、GIF RGBA 合成与帧差抽帧
│   └── store.py                         # 新增：S3 存取封装 + 进程内有界 LRU base64 缓存
├── tools/
│   ├── view_image.py                    # 新增：view_image 工具（path/url/attachment_id 互斥）
│   ├── web_fetch.py                     # 修改：拒绝 image/* 时提示改用 view_image
│   ├── builtin.py                       # 修改：注册 view_image（视觉主模型或配 vision_model 时启用）
│   └── dispatcher.py                    # 修改：ToolOutcome 支持携带附件引用供 loop 落库
├── agent/
│   ├── loop.py                          # 修改：将工具返回的附件引用写入 role="tool" 与 ToolEndEvent
│   ├── events.py                        # 修改：ToolEndEvent 增加可选 attachments 轻量引用数组
│   ├── compaction.py                    # 修改：estimate_message 计入在窗图片 token
│   └── runner.py                        # 修改：start_run 接收并校验用户 attachment_ids
├── llm/openai_client.py                 # 修改：按 input_modalities 投影 user/tool 图片与超窗卸载
├── telemetry.py                         # 修改：脱敏 wire 中的 data:image/...;base64,...
├── api/
│   ├── routes/attachments.py            # 新增（Phase 2）：上传/预览图片附件端点（鉴权 + 归属校验）
│   ├── routes/sessions.py               # 修改（Phase 2）：CreateRunIn 接受 attachment_ids
│   └── routes/models.py                 # 修改（Phase 2）：暴露模型 input_modalities 给前端
└── tests/
    ├── test_image_attachments.py        # 新增：缩放/GIF 合成抽帧/S3 与 LRU 缓存/归属隔离测试
    ├── test_view_image.py               # 新增：互斥参数/SSRF/blocked_urls/双轨路由/web_fetch 提示
    └── test_openai_client.py            # 修改：视觉投影、合成 user 注入、纯文本占位与超窗卸载

frontend/src/                            # Phase 2
├── lib/{types.ts,api.ts,chat-state.ts}  # 修改：附件上传、Bearer ObjectURL 缓存与历史 attachments 重建
└── features/chat/{Composer.tsx,MessageList.tsx,ToolCallCard.tsx}  # 修改：粘图预览、消息缩略图与 view_image 展开图集

docs/arch/{README.md,runtime.md}         # 修改：同步新表、S3 前缀、工具矩阵与多模态投影契约
```

## 7. 验收标准与风险点

### 验收标准
1. **模型能力分流**：主模型声明 `["text", "image"]` 时，用户粘图与 `view_image` 产出的图片在 wire 中正确转为 `image_url`（工具图经合成 `role: "user"` 附着，前端不出现假用户气泡）；切换至仅 `["text"]` 模型时，历史图片稳定投影为占位文本不报 400，调用 `view_image` 走 `vision_model` 返回文本；两者均未开启时不注册 `view_image`。
2. **GIF 关键帧与回归**：对多帧增量 GIF（如 GAIA L2 Replit `formatting.gif`）能无残影合成并抽取包含关键动作帧的静态图，支持按时间区间二次精抽；`web_fetch` 遇 `image/*` 明确提示切 `view_image`。
3. **安全与存储不变量**：`messages.content`、Redis Stream、OTel Span 绝不包含 base64；`view_image` 对非法/多参组合、私网 SSRF URL、`blocked_urls` 与跨会话 `attachment_id` 全部拒绝；多实例切换后可从 S3 重建图片无损回放。
4. **前端粘图与工具回显（Phase 2）**：支持在 `Composer` 粘贴/选择 PNG/JPEG/WebP/GIF 上传预览，单条 `user` 消息同时携带文字与图片，刷新历史正确展示缩略图；`view_image` 的 `ToolCallCard` 展开后能展示模型实际查看的静态图或带时间戳的 GIF 关键帧（支持点击放大）。

### 风险点与缓解
- **MySQL 存量迁移**：`messages` 新增 `attachments` 列与新建 `attachments` 表需按多实例规范走发布前手工 DDL，严禁运行期 `ALTER TABLE`。
- **兼容网关对连续 `user` 或 `tool → user` 的挑剔**：部分 OpenAI 兼容网关要求 `tool` 后紧跟 `assistant` 才允许 `user`（如 `pi` 中的 `requiresAssistantAfterToolResult`）；首版默认标准 `tool → synthetic user`，若具体 provider 拒绝再按 provider 配置开关补空确认 `assistant` 过渡。
- **大图内存与压缩风暴**：严格限制源图解码像素上限（如 4096×4096 / `Image.MAX_IMAGE_PIXELS` 防解压炸弹），`Pillow` 解码放线程池（`asyncio.to_thread`）避免阻塞事件循环。
- **离线评测无真实 S3**：生产 `AttachmentStore` 只面向 S3（绝不加本地磁盘回退分支）；未配置 S3 时生产上传端点直接返回 503，离线评测（`evals`）与单测按依赖注入在测试/评测层传入内存存储替身，遵守无测试耦合护栏。
