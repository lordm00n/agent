# LLM Wiki —— agent 开发知识库

这个目录是给 agent(以及人类协作者)看的项目开发知识库:告诉你在这个仓库里写代码时应该注意什么、为什么是这样设计的。

## 这是什么

- `guardrails/` 是知识主体:每页一个主题,包含规则(Rule)、背景(Context)与示例(Examples)。
- 页面按 `SCHEMA.md` 的契约编写,保证格式一致。
- `assets/` 存放页面引用的图表等静态素材;`archives/` 存放已失效的页面(只进不改)。

## Agent 使用规则

1. 在编写或修改代码之前,先看下方索引,找出与你要触碰的 `area` 相关的页面。
2. `severity: must` 的页面是硬性约束,违反即视为 bug,必须遵守。
3. `severity: should` 是强烈建议,偏离时需说明理由;`severity: context` 是背景知识,按需阅读。
4. 拿不准某个改动是否触碰某条规则时,宁可先读页面再动手。

## 索引

| 页面 | area | severity | 摘要 |
|---|---|---|---|
| [general-test-required](guardrails/general-test-required.md) | general | must | 行为改动必须附带 pytest 测试;每个测试必须有注释说明意图,方便 review |
| [general-no-test-coupling](guardrails/general-no-test-coupling.md) | general | must | 禁止在生产业务代码中耦合测试环境或测试替身(如 SQLite)的兼容分支,测试适配留在测试层 |
| [backend-multi-instance-concurrency](guardrails/backend-multi-instance-concurrency.md) | backend | must | 后端必须遵守多实例隔离、父行锁/CAS 并发写、不可变对象、DB 时钟与长连接释放约束 |
| [backend-logic-placement](guardrails/backend-logic-placement.md) | backend | should | 不设 services 目录:逻辑按包分工存放,领域规则出现时住进所属概念的包 |

## 维护规则

- 新增页面:按 `SCHEMA.md` 的格式写,放进 `guardrails/`,并登记到上面的索引表。
- 页面失效:整体移入 `archives/`,页首加 `> Superseded by: ... / Reason: ...`,并从索引表移除。
- `guardrails/` 保持扁平 + 命名前缀;页面数超过约 20 篇时,再按 `area` 拆子目录(届时同步更新本文件与 `SCHEMA.md`)。
