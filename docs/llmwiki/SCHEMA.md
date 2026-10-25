# SCHEMA —— llmwiki 页面契约

`guardrails/` 下的每页必须遵守本契约。`README.md` 与本文件不受此约束。

## 文件命名

`{area}-{kebab-主题}.md`,例如 `tools-path-safety.md`、`general-test-required.md`。

`area` 取值:`backend` | `frontend` | `tools` | `api` | `general`(跨领域/全仓库规则)。

## Frontmatter

每个页面必须以 YAML frontmatter 开头:

```yaml
---
title: 一句话标题,规范语气(必须…/禁止…/应该…)
area: general
severity: must      # must | should | context
last_updated: 2026-10-25
---
```

- `title`:一句话标题
- `severity`:
  - `must` —— 硬性约束,违反即 bug
  - `should` —— 强烈建议,偏离需说明理由
  - `context` —— 纯背景/机制说明,无规范性要求
- `last_updated`:ISO 日期,每次实质修改时更新

## 正文结构

三段式,按顺序:

1. `## Rule` —— 规范性语句("必须…/禁止…/应该…")。`severity: must` 的页面此段不可省略。
2. `## Context` —— 为什么有这条规则 + 相关机制背景。描述型知识放在这里,不单开目录。
3. `## Examples` —— 正/反例代码片段,可选;`must` 页面建议提供。

## 生命周期

- 页面失效时不删除:整体移入 `archives/`,页首追加 `> Superseded by: <页面> / Reason: <原因>`,原文此后不再修改。
- `archives/` 不维护索引,靠文件名与页首说明可考即可。

## 目录职责

| 目录 | 职责 |
|---|---|
| `guardrails/` | 全部活知识页,扁平存放 |
| `archives/` | 失效页面,只进不改 |
| `assets/` | 页面引用的图表/截图等素材,以相对路径引用 |
